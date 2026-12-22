"""Entry clocks, option coverage and immutable, account-free shadow studies."""

from copy import deepcopy
from dataclasses import replace
from functools import partial

import pytest

from app.services.flow_entry_quality import quality
from app.services.flow_etf import marker, warning
from scripts import flow_warning_audit as audit
from scripts.flow_entry_timing import decision, single_slot, size_200, stats
from scripts.flow_equity_mtf_replay import replay
from scripts.flow_strategy_watch import compare
from tests.test_flow_equity_mtf_replay import KEY, prices
from tests.test_flow_etf import CLOSE, MIN, OPEN, series
from tests.test_flow_etf_routing import snapshot
from tests.test_flow_strategy_watch import sessions


@pytest.mark.parametrize("d", [1, -1])
def test_early_entry_cannot_see_confirmation(d):
    rows = series(80, 70, d)
    item = warning("SPY", rows[:70], CLOSE)
    i, signal = decision(item, rows[:70], 69, 71, policy="early")
    assert i == 69 and signal.ts == rows[69].ts
    rows[71] = replace(rows[71], close=item["level"] - d)
    assert decision(item, rows, 69, 71, policy="current")[1] is None
    assert decision(item, rows, 69, 71, policy="early") == (i, signal)
    assert decision(item, rows, 69, 71, policy="aligned")[1] is None
    rows = series(72, 72, d)
    item = warning("QQQ", rows, CLOSE)
    assert decision(item, rows, 71, 74, policy="aligned")[1].ts == rows[71].ts


@pytest.mark.parametrize("d", [1, -1])
def test_quality_uses_pre_warning_atr_and_frozen_level(d):
    rows = series(72, 70, d)
    item = warning("SPY", rows[:70], CLOSE)
    result = quality(item, rows)
    assert result["delay"] == 2 and not result["distance"]
    rows[-3] = replace(rows[-3], high=150)
    rows[-1] = replace(rows[-1], close=item["level"] + d * 0.08)
    q = quality(item, rows)
    assert q["atr"] == result["atr"] and q["distance"] and q["pullback"]
    assert quality(item, rows[:-1]) is None
    assert quality(item, rows[:60] + rows[61:]) is None
    assert quality(item, rows + [rows[-1]]) is None


def test_warning_uses_previously_known_contract_then_first_post_warning_price():
    # Warning = due - 2 min. Only the first code has a print before the decision.
    tape = {
        KEY: prices({-3: 1.55, -2: 1.61, -1: 0.8}),
        KEY.replace("102000", "102500"): prices({-2: 1.5, -1: 2.3}),
    }
    clock = dict(delay=False, prior_minute=True, decision=partial(decision, policy="early"))
    (event,) = replay("NVDA", series(110), tape, **clock)
    assert event["selection_price"] == 1.55 and event["entry"] == 1.61
    assert event["decision_at"] == event["ts"] == event["entry_at"]
    assert event["net"] < 0 and event["status"] == "complete"
    (gap,) = replay("NVDA", series(110), {KEY: prices({-3: 1.55, -1: 0.8})}, **clock)
    assert gap["status"] == "no_entry_print" and "net" not in gap
    with pytest.raises(ValueError):
        replay("NVDA", series(110), tape, prior_minute=True)


def test_personal_size_reprices_quantities_without_changing_model():
    item = dict(
        status="complete",
        entry=1.06,
        exit=1.4,
        qty=3,
        events=[
            dict(action="ADD", price=1.1, qty=2),
            dict(action="TP1", price=1.32, qty=2),
            dict(action="TP2", price=1.6, qty=2),
        ],
    )
    before = deepcopy(item)
    sized = size_200(item)
    assert item == before and sized["qty"] == 2
    assert [e["qty"] for e in sized["events"]] == [1, 1, 1]
    assert sized["gross"] == 110 and sized["stress"] < sized["net"] < 110
    assert size_200(dict(item, entry=3.01)) is None
    assert stats([dict(status="path_gap")])["win_pct"] is None


def test_single_slot_prevents_same_minute_reuse_and_unknown_exit_freezes_day():
    def at(n):
        return (OPEN + n * MIN).isoformat()

    first = dict(symbol="SPY", entry_at=at(30), exit_at=at(35), status="complete")
    second = dict(first, symbol="QQQ", entry_at=at(35))
    third = dict(symbol="TSLA", entry_at=at(36), status="path_gap")
    last = dict(first, entry_at=at(50))
    assert single_slot([last, third, first, second]) == [first, third]


def test_replay_stops_on_second_consecutive_net_loss_and_resets_next_day():
    def trade(minute, net):
        return dict(
            symbol="SPY", status="complete", entry_at=(OPEN + minute * MIN).isoformat(),
            exit_at=(OPEN + (minute + 1) * MIN).isoformat(), net=net,
        )

    events = [trade(i * 5, pnl) for i, pnl in enumerate([-1, 0, -2, 4, -1, -3, 50, 10])]
    events.append(trade(1440, 12))
    assert single_slot(events, stop_after_two=True) == events[:6] + [events[-1]]
    assert single_slot(events) == events


def test_real_alert_study_excludes_later_confirmation_quotes_and_duplicates(monkeypatch):
    rows = series(90)
    item = warning("QQQ", rows[:70], CLOSE)
    item.update(live=True, status="failed")
    state = dict(receipts={marker(item): 20}, etf_watch=dict(events=[item, item]))
    source = (
        OPEN.date(),
        {"QQQ": {b.ts: b for b in rows}},
        {"QQQ": {b.ts: b.ts for b in rows}},
        {("QQQ", rows[71].ts): {}},
    )
    monkeypatch.setattr(audit, "read_polls", lambda *a, **kw: source)
    stats_today = audit.summarize(list(audit.observe(None, state)))["all"]
    assert stats_today["warnings"] == stats_today["missing_snapshot"] == 1
    assert stats_today["option_win_pct"] is None
    assert stats_today["underlying_15m"]["count"] == 1
    state["receipts"].clear()
    assert not list(audit.observe(None, state))


def test_unclassified_warning_cannot_become_a_winning_filter_by_omission():
    result = compare(sessions(), features={})
    key = "个股 / 入场过滤 / 限制追价"
    assert result["comparisons"][key]["omitted"] == 5
    assert key not in result["leads"] and not result["auto_switch"]


@pytest.mark.parametrize("case", ["due_only", "trigger_only", "failed", "late", "gap"])
def test_warning_v2_independent_confirmation_shadow(monkeypatch, tmp_path, case):
    rows = series(90)
    item = warning("QQQ", rows[:70], CLOSE)
    item.update(live=True, entry_timing="warning_v2", status="unpriced", close=item["price"])
    state = dict(etf_watch=dict(events=[item, item], warning_since=item["ts"]))
    before = deepcopy(state)
    if case == "failed":
        rows[71] = replace(rows[71], low=101, close=101.1)
    ticks = {b.ts: b.ts for b in rows}
    if case == "late":
        ticks[rows[71].ts] = rows[71].ts.replace(second=26)
    quotes = {}
    for n in [72, 73, 74] if case == "due_only" else [70]:
        q = snapshot(n)
        quotes["QQQ", rows[n - 1].ts] = {q.timestamp: {q.code: q}}
    source = OPEN.date(), {"QQQ": {b.ts: b for b in rows}}, {"QQQ": ticks}, quotes
    if case == "gap":
        del source[1]["QQQ"][rows[71].ts]
    monkeypatch.setattr(audit, "read_polls", lambda *a, **kw: source)
    result, features = audit.audit(tmp_path, [(OPEN.date(), state)])
    assert not features and state == before and not result["auto_switch"]
    assert result["groups"]["all"]["warnings"] == 0
    early, old = result["warning_v2"]["all"], result["confirmation_shadow"]["all"]
    assert early["warnings"] == old["warnings"] == 1
    assert early["underlying_15m"]["count"] == (0 if case == "gap" else 1)
    assert early["missing_bar"] == 0
    if case == "due_only":
        assert early["missing_snapshot"] == old["confirmed"] == old["complete"] == 1
        assert old["priced_net_usd"] is not None and early["priced_net_usd"] is None
    elif case == "trigger_only":
        assert early["path_gaps"] == old["confirmed"] == old["missing_snapshot"] == 1
        assert old["underlying_15m"]["count"] == 1 and old["priced_net_usd"] is None
    elif case == "failed":
        assert old["failed_confirmation"] == 1 and old["confirmed"] == 0
    else:
        assert old["missing_bar"] == 1 and old["confirmed"] == 0
