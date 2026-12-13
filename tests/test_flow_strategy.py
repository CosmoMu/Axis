from datetime import UTC, datetime, timedelta

import pytest

from app.services.flow_strategy import Bar, compare, detect, exit_check, replay
from app.services.trading_calendar import ET

START = datetime(2026, 12, 7, 9, 31, tzinfo=ET)


def bar(i: int, o=100.0, h=100.3, low=99.7, c=100.0, start=START) -> Bar:
    return Bar(start + timedelta(minutes=i), o, h, low, c, 1000)


def sweep(start=START) -> list[Bar]:
    return [bar(i, start=start) for i in range(20)] + [
        bar(20, 99.8, 100.4, 99.5, 100.1, start=start)
    ]


def test_entry_at_next_open_both_touched_costs_and_timestamp_conversion():
    bars = sweep()
    signal = detect(bars, "sweep")
    assert signal and signal.direction == "CALL"
    assert not replay(bars, "sweep")
    bars.append(bar(21, 100.2, 105, 95, 101, START.astimezone(UTC)))
    [trade] = replay(bars, "sweep")
    assert trade.signal == signal
    assert trade.entry == 100.2
    assert trade.entry_ts == bars[21].ts - timedelta(minutes=1)
    assert trade.reason == "SL"
    assert trade.exit == signal.stop
    assert trade.shares == 99
    fee = 4 + 0.0001 * 99 * (trade.entry + trade.exit)
    assert trade.net == pytest.approx(99 * (trade.exit - trade.entry) - fee)
    assert trade.r < -1
    assert exit_check(signal, bar(22, 96, 98, 93, 95)) == (96, "SL")


def test_missing_bars_early_market_close_and_session_boundaries():
    first = sweep()
    assert detect(first[1:], "sweep") is None
    assert detect(first[:5] + first[6:], "sweep") is None
    assert detect(first + [first[-1]], "sweep") is None
    assert detect(first + [bar(390)], "sweep") is None
    assert detect(sweep(START - timedelta(days=1)), "sweep") is None
    with pytest.raises(ValueError, match="complete"):
        compare({"QQQ": first})
    early = START.replace(month=11, day=27)
    rows = [bar(i, start=early) for i in range(210)]
    rows.extend(bar(i) for i in range(390))
    report = compare({"QQQ": rows})
    assert report["sessions"] == 2
    assert report["winner"] is None
    assert report["strategies"]["sweep"]["test"]["win_rate"] is None


def test_timeout_no_forced_close_on_partial_data_and_gap_invalidates_entry():
    seq = sweep()
    assert not replay(seq + [bar(21, 98, 99, 97, 98)], "sweep")
    seq.extend(bar(i) for i in range(21, 30))
    assert not replay(seq, "sweep")
    [trade] = replay(seq + [bar(30)], "sweep")
    assert trade.exit_ts - trade.entry_ts == timedelta(minutes=10)
    assert trade.reason == "TIME"


def test_other_setups_and_trend_fee_filter():
    flat = [bar(i) for i in range(20)]
    orb = flat[:18] + [bar(i, 100.4, 100.6, 100.3, 100.5) for i in (18, 19)]
    signal = detect(orb + [bar(20, 100.4, 100.9, 100.25, 100.8)], "orb")
    assert signal and signal.direction == "CALL"
    signal = detect(orb + [bar(20, 100.1, 100.6, 100.0, 100.5)], "vwap")
    assert signal and signal.direction == "CALL"
    signal = detect(flat + [bar(20, 100, 100.1, 99.2, 99.4)], "trend")
    assert signal and signal.direction == "PUT" and signal.max_minutes == 40
    assert exit_check(signal, bar(22, 104, 104, 96, 96)) == (104, "SL")
    tiny = [bar(i, 100, 100.01, 99.99, 100) for i in range(20)]
    assert detect(tiny + [bar(20, 100, 100.01, 99.97, 99.98)], "trend") is None


def test_holdout_changes_do_not_change_selection():
    rows = []
    for i in range(5):
        start = START + timedelta(days=i)
        rows.extend(sweep(start))
        rows.extend(bar(j, start=start) for j in range(21, 390))
    baseline = compare({"QQQ": rows})
    assert baseline["split"] == "2026-12-10"
    assert baseline["winner"] == "sweep"
    rows[3 * 390 + 21] = bar(21, 100, 110, 100, 105, START + timedelta(days=3))
    changed = compare({"QQQ": rows})
    assert changed["winner"] == baseline["winner"]
    one, two = (r["strategies"]["sweep"] for r in (baseline, changed))
    assert one["train"] == two["train"]
    assert one["test"]["net"] < two["test"]["net"]


@pytest.mark.parametrize(("win", "count"), [(False, 2), (True, 3)])
def test_daily_loss_limit_and_trade_count_reset_each_session(win, count):
    rows = []
    for day in (START, START + timedelta(days=1)):
        for i in range(110):
            if i in (20, 42, 64, 86):
                rows.append(bar(i, 99.8, 100.4, 99.5, 100.1, day))
            elif i in (21, 43, 65, 87):
                rows.append(bar(i, 100, 103 if win else 100, 100 if win else 97, 100, day))
            else:
                rows.append(bar(i, start=day))
    trades = replay(rows, "sweep")
    assert len(trades) == 2 * count
    assert all((t.net > 0) == win for t in trades)


def test_cooldown_starts_at_exit():
    seq = sweep() + [bar(21, 100, 103, 100, 100)]
    seq.extend(bar(i) for i in range(22, 30))
    seq.extend([bar(30, 99.8, 100.4, 99.25, 100.1)])
    assert detect(seq, "sweep") is not None
    assert len(replay(seq + [bar(31, 100, 104, 100, 100)], "sweep")) == 1
