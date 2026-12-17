"""Local minute fixtures only. No credentials, market connection or Discord."""

import json
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from app.services import flow_shadow as shadow
from app.services.flow_strategy import Bar, _cost
from app.services.flow_universe import session_symbols
from app.services.flow_weighted import ACTIVE, FAMILIES, Candidate, Signal, candidates
from app.services.trading_calendar import ET

START = datetime(2026, 12, 7, 9, 31, tzinfo=ET)
MINUTE = timedelta(minutes=1)
CLOSE = START.replace(hour=16, minute=0)


def session():
    rows = [Bar(START + i * MINUTE, 100, 100.3, 99.7, 100, 1000) for i in range(390)]
    rows[69] = Bar(rows[69].ts, 100, 100.8, 99.9, 100.7, 1700)
    return rows


def tick(state, rows, i, symbol="NVDA"):
    shadow.observe(state, {symbol: rows[: i + 1]}, rows[i].ts, CLOSE)


def trades(state, plan=ACTIVE):
    return [t for t in state["shadow"]["trades"] if t["plan"] == plan.key]


def test_pending_next_open_repeat_restart_timeout_and_no_primary_mutation():
    rows = session()
    rows[70] = replace(rows[70], open=100.2)
    state = {"trades": [{"symbol": "NVDA"}], "seen": {"NVDA": "primary"}}
    primary = json.dumps(state)
    tick(state, rows, 69)
    assert len(set(state["shadow"]["plans"])) == 7
    assert {p.family for p in shadow.PLANS} == set(FAMILIES)
    assert trades(state)[0]["score"] == 80
    assert trades(state, replace(ACTIVE, profile="equal"))[0]["score"] == 70
    assert trades(state)[0]["status"] == "pending" and "entry" not in trades(state)[0]
    before = json.dumps(state)
    state = json.loads(before)
    tick(state, rows, 69)
    tick(state, rows, 68)
    assert json.dumps(state) == before
    tick(state, rows, 70)
    assert trades(state)[0]["entry"] == 100.2
    assert trades(state)[0]["status"] == "open"
    state = json.loads(json.dumps(state))
    tick(state, rows, 84)
    [trade] = trades(state)
    assert trade["shares"] == 99 and trade["exit"] == 100
    assert trade["exit_at"] == rows[84].ts.isoformat() and trade["reason"] == "TIME"
    expected = -0.2 * 99 - _cost(99, 100.2, 100)
    assert trade["net"] == pytest.approx(expected)
    assert trade["stress"] == pytest.approx(expected - 99 * 200.2 * 0.0001)
    assert state.pop("shadow")["minutes"] == {"NVDA": 3}
    assert json.dumps(state) == primary


def test_invalid_future_and_stale_prefixes_do_not_backfill_signals():
    rows = session()
    for invalid in (rows[:69], rows, rows[1:70], rows[:9] + rows[10:70], rows[:70] + rows[69:70]):
        state = {}
        shadow.observe(state, {"NVDA": invalid}, rows[69].ts, CLOSE)
        assert not state["shadow"]["seen"]
        tick(state, rows, 70)
        assert not trades(state)
    state = {}
    shadow.observe(state, {"QQQ": rows[:70]}, rows[69].ts + timedelta(seconds=30), CLOSE)
    assert not trades(state)


def test_observe_uses_current_ranked_stocks_without_reactivating_gold():
    rows = session()
    state = {}
    with session_symbols(["PLTR"]):
        batch = dict.fromkeys(("GOOGL", "PLTR", "GLD", "F"), rows[:70])
        shadow.observe(state, batch, rows[69].ts, CLOSE)
    assert {trade["symbol"] for trade in trades(state)} == {"GOOGL", "PLTR"}
    assert set(state["shadow"]["seen"]) == {"GOOGL", "PLTR"}


def test_missing_entry_or_exit_is_unpriced_and_settlement_final():
    rows = session()
    state = {}
    tick(state, rows, 69)
    tick(state, rows, 69, "QQQ")
    tick(state, rows, 70, "QQQ")
    shadow.observe(state, {"NVDA": rows[:70] + rows[71:72]}, rows[71].ts, CLOSE)
    shadow.observe(state, {}, rows[72].ts, CLOSE)
    shadow.settle_shadow(state)
    assert {t["reason"] for t in trades(state)} == {"NO_ENTRY", "NO_EXIT"}
    assert all(t["status"] == "missing" and "net" not in t for t in trades(state))
    before = json.dumps(state)
    shadow.settle_shadow(state)
    tick(state, rows, 84)
    assert json.dumps(state) == before


@pytest.mark.parametrize("gap", [False, True])
def test_contiguous_recovery_resolves_first_touch_ties_and_open_gap(gap):
    rows = session()
    rows[70] = Bar(rows[70].ts, 104 if gap else 100, 105, 98, 101, 1000)
    state = {}
    tick(state, rows, 69)
    shadow.observe(state, {}, rows[70].ts, CLOSE)
    tick(state, rows, 77)
    [trade] = trades(state)
    if gap:
        assert trade["status"] == "skipped" and "net" not in trade
    else:
        assert trade["reason"] == "SL" and trade["exit"] == trade["stop"]
        assert trade["exit_at"] == rows[70].ts.isoformat()


@pytest.mark.parametrize(
    ("loss", "reverse", "count"), [(True, True, 2), (False, False, 2), (False, True, 3)]
)
def test_per_symbol_cooldown_losses_direction_and_daily_cap(monkeypatch, loss, reverse, count):
    rows = session()
    starts = (69, 84, 85, 101, 117, 240)
    for i in starts:
        put = reverse and i in (101, 117)
        rising = put == loss
        rows[i + 1] = (
            Bar(rows[i + 1].ts, 100, 102, 100, 101, 1000)
            if rising
            else Bar(rows[i + 1].ts, 100, 100, 98, 99, 1000)
        )

    def triggers(prefix, family, *, latest):
        assert latest
        i = len(prefix) - 1
        if i in starts:
            put = reverse and i in (101, 117)
            stop, target = (101, 99) if put else (99, 101)
            sig = Signal(family, prefix[-1].ts, "PUT" if put else "CALL", 100, stop, target, 15, "")
            yield Candidate(i, sig, (True,) * 10)

    monkeypatch.setattr(shadow, "candidates", triggers)
    monkeypatch.setattr(shadow, "_possible", lambda _: {"first"})
    state = {}
    for i in starts:
        tick(state, rows, i)
    assert len(trades(state)) == count
    assert [t["ts"] for t in trades(state)[:2]] == [rows[i].ts.isoformat() for i in (69, 85)]
    tick(state, rows, 240, "QQQ")
    assert trades(state)[-1]["symbol"] == "QQQ"


def test_prefilter_never_excludes_a_real_candidate():
    rows = session()
    for i in range(21, 390, 7):
        d = -1 if i % 2 else 1
        rows[i] = Bar(rows[i].ts, 100, 101.1, 98.9, 100 + d, 2000)
    for family in FAMILIES:
        for item in candidates(rows, family):
            assert family in shadow._possible(rows[: item.index + 1])
