"""Opening filters use identical causal candidates and separate daily books."""

import hashlib
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from app.services.flow_strategy import Bar
from app.services.trading_calendar import ET
from scripts import flow_opening_replay as replay

OPEN = datetime(2026, 12, 7, 9, 31, tzinfo=ET)
MINUTE = timedelta(minutes=1)


def series(trigger=71, volume=1250):
    bars = [Bar(OPEN + i * MINUTE, 100, 100.3, 99.7, 100, 1000) for i in range(140)]
    bars[69] = replace(bars[69], close=100.2)
    bars[trigger] = Bar(bars[trigger].ts, 100, 100.8, 99.9, 100.7, volume)
    return bars


@pytest.mark.parametrize("plan", replay.PLANS.values())
def test_production_score_volume_completed_cut_and_next_open(plan):
    assert not list(replay.morning(series(volume=1249), [], plan, "QQQ"))
    bars = series()
    (item,) = replay.morning(bars, [], plan, "QQQ")
    assert item["score"] == 80 and item["rvol"] == 1.25
    assert item["asof"] == bars[69].ts.isoformat()
    assert item["ts"] == bars[71].ts.isoformat()
    assert item["entry"] == bars[72].open != item["reference"]
    assert item["reason"] == "TIME" and item["exit_at"] == bars[86].ts.isoformat()
    assert item["net"] == -6 and item["stress"] == -8
    # A later minute hitting both target and stop must affect only the outcome.
    bars[72] = replace(bars[72], high=105, low=95, volume=1e9)
    changed = next(replay.morning(bars, [], plan, "QQQ"))
    for k in ("asof", "ts", "label", "score", "rvol", "reference", "target", "stop"):
        assert item[k] == changed[k]
    assert changed["reason"] == "SL" and changed["exit"] == item["stop"]


def test_last_eligible_minute_and_invalid_next_open():
    plan = replay.ACTIVE
    last = next(replay.morning(series(119), [], plan, "QQQ"))
    assert datetime.fromisoformat(last["ts"]).time() == replay.END
    assert not list(replay.morning(series(120), [], plan, "QQQ"))
    bars = series()
    bars[72] = replace(bars[72], open=96, low=96)
    skipped = next(replay.morning(bars, [], plan, "QQQ"))
    assert skipped["reason"] == "SKIP_ENTRY"
    assert not any(replay.select([skipped], "base"))


def position(offset, label="neutral", net=1, side="CALL"):
    ts = OPEN + offset * MINUTE
    return dict(
        ts=ts.isoformat(),
        exit_at=(ts + 15 * MINUTE).isoformat(),
        label=label,
        side=side,
        entry=100,
        net=net,
    )


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("base", [True, True, True, True]),
        ("guard", [False, True, True, True]),
        ("trend", [False, False, True, True]),
        ("aligned", [False, False, False, True]),
    ],
)
def test_masks_are_distinct_and_do_not_reinterpret_neutral(mode, expected):
    labels = ("conflict", "range", "neutral", "aligned")
    assert [replay.select([position(35, label)], mode)[0] for label in labels] == expected


def test_filter_before_replaying_history_can_open_a_later_slot():
    rows = [position(20, "conflict"), position(21), position(50), position(51)]
    assert replay.select(rows, "base") == [True, False, True, False]
    assert replay.select(rows, "guard") == [False, True, False, True]
    # A position can re-open exactly fifteen minutes after exit but not sooner.
    assert replay.select([position(20), position(49), position(50)], "base") == [True, False, True]


def test_daily_loss_side_and_position_limits():
    rows = [position(i) for i in (20, 50, 80, 110, 140)]
    rows[-2]["side"] = rows[-1]["side"] = "PUT"
    assert replay.select(rows, "base") == [True, True, False, True, False]
    rows[0]["net"] = rows[1]["net"] = -1
    assert replay.select(rows, "base") == [True, True, False, False, False]


def test_drawdown_groups_simultaneous_exits_and_costs():
    items = [
        dict(position(i, net=net), base=True, day="2026-12-07", reason="TIME", stress=net - 2)
        for i, net in [(90, 6), (50, -12), (20, 5), (50, 10)]
    ]
    s = replay.stats(items, "base")
    assert s["dd"] == 2 and s["net"] == 9 and s["stress"] == 1
    assert s["trade_days"] == 1 and s["win_pct"] == 75
    assert replay.stats([], "base")["win_pct"] is None


def test_reject_modified_or_partial_snapshot(tmp_path):
    path = tmp_path / "test.csv"
    path.write_text("time,open,high,low,close,volume\n2026-12-07T09:31:00-05:00,1,1,1,1,5\n")
    with pytest.raises(ValueError, match="digest"):
        replay.read_chunk(path, "unexpected")
    with pytest.raises(ValueError, match="Incomplete"):
        replay.read_chunk(path, hashlib.sha256(path.read_bytes()).hexdigest())


def test_w1_budget_path_preserves_the_final_etf_equity_cost_check():
    bars = [
        Bar(b.ts, b.open + 900, b.high + 900, b.low + 900, b.close + 900, b.volume)
        for b in series()
    ]
    raw = replay.detect_weighted(bars[:72], replay.ACTIVE, require_equity_cost=False)
    assert raw and replay.breakout_volume(bars, 71) >= replay.MIN_BREAKOUT_VOLUME
    assert not replay.equity_cost_ok(raw.reference, abs(raw.reference - raw.stop))
    assert not list(replay.morning(bars, [], replay.ACTIVE, "SPY"))


def test_last_fifty_sessions_are_calendar_based_not_signal_based():
    days = [(OPEN + i * timedelta(days=1)).date() for i in range(91)]
    reports = list(replay.summarize([], days))
    assert len(reports) == len(replay.PLANS) * len(replay.MODES) * (len(replay.ETFS) + 1) * 3
    assert all(r["end"] == days[-51].isoformat() for r in reports if r["period"] == "early")
    assert all(r["start"] == days[-50].isoformat() for r in reports if r["period"] == "late")
