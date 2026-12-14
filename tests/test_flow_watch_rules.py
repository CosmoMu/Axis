"""Pure observation rules on synthetic, completed one-minute bars."""

from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from app.services.flow_strategy import Bar
from app.services.flow_watch import choose, watch_candidates
from app.services.trading_calendar import ET

MINUTE = timedelta(minutes=1)
START = datetime(2026, 12, 14, 9, 31, tzinfo=ET)


def series(count, start=START):
    return [Bar(start + i * MINUTE, 100, 100.25, 99.75, 100, 1000) for i in range(count)]


def breakout(bar, *, down=False, volume=1500):
    if down:
        return Bar(bar.ts, 100, 100.05, 99.2, 99.3, volume)
    return Bar(bar.ts, 100, 100.8, 99.95, 100.7, volume)


def test_each_live_prefix_matches_replay_without_future_prices_or_volume():
    rows = series(45)
    rows[5] = breakout(rows[5])
    rows[15] = breakout(rows[15], down=True)
    rows[36] = breakout(rows[36])
    rows[37] = Bar(rows[37].ts, 100.7, 101.55, 100.65, 101.4, 1600)
    rows[40] = replace(rows[40], high=150, close=101, volume=10**8)
    replay = list(watch_candidates("SPY", rows))
    # A second consecutive rolling breakout at index 37 is not a fresh crossing.
    assert [(e.index, e.kind, e.side, e.level) for e in replay] == [
        (5, "OR5", "CALL", 100.25),
        (15, "OR15", "PUT", 99.75),
        (36, "R20", "CALL", 100.25),
    ]
    assert replay[0].strength == 70 and replay[0].aligned_15 is None
    for i in range(len(rows)):
        live = list(watch_candidates("SPY", rows[: i + 1], latest=True))
        assert live == [event for event in replay if event.index == i]


@pytest.mark.parametrize("start", [5, 15])
def test_first_close_consumes_only_its_own_side_even_below_threshold(start):
    rows = series(start + 3)
    rows[start + 1] = breakout(rows[start + 1])
    assert list(watch_candidates("QQQ", rows[:-1], latest=True))
    rows[start] = breakout(rows[start], volume=1100)
    rows[start + 2] = breakout(rows[start + 2], down=True, volume=4000)
    assert not list(watch_candidates("QQQ", rows[:-1], latest=True))
    [event] = watch_candidates("QQQ", rows)
    assert event.index == start + 2 and event.side == "PUT"


def test_strength_uses_only_closed_five_and_fifteen_minute_groups():
    rows = series(16)
    rows[14] = replace(rows[14], close=100.1)
    rows[15] = breakout(rows[15])
    [event] = watch_candidates("AMD", rows, latest=True)
    assert event.aligned_5 and event.aligned_15
    assert event.strength == 100 and event.volume_ratio == 1.5


def test_rolling_window_starts_after_thirty_minutes_and_drops_old_extremes():
    rows = series(31)
    rows[0] = replace(rows[0], high=102)
    rows[10] = replace(rows[10], high=100.4)
    rows[30] = breakout(rows[30])
    [event] = watch_candidates("AMD", rows)
    assert event.kind == "R20" and event.level == 100.4
    rows[29] = breakout(rows[29])
    assert not list(watch_candidates("AMD", rows[:30]))


@pytest.mark.parametrize(
    ("start", "last"),
    [(START, (15, 20)), (datetime(2026, 11, 27, 9, 31, tzinfo=ET), (12, 54))],
)
def test_last_trigger_minute_respects_regular_and_short_sessions(start, last):
    cutoff = start.replace(hour=last[0], minute=last[1])
    for offset in (0, 1):
        rows = series((cutoff - start) // MINUTE + 1 + offset, start)
        rows[-1] = breakout(rows[-1])
        events = list(watch_candidates("GLD", rows, latest=True))
        assert [event.ts for event in events] == ([cutoff] if not offset else [])


def candidate(symbol, index):
    rows = series(index + 1)
    rows[-1] = breakout(rows[-1])
    return next(watch_candidates(symbol, rows, latest=True))


def test_choose_breaks_ties_by_volume_then_symbol_regardless_of_input_order():
    a = candidate("AMD", 30)
    b = replace(a, symbol="QQQ")
    c = replace(a, symbol="SPY", volume_ratio=2)
    d = replace(a, symbol="GLD", strength=90)
    for group, winner in [([a, b], a), ([a, b, c], c), ([a, b, c, d], d)]:
        assert choose(group, []) == choose(group[::-1], []) == [winner]


def test_choose_global_and_symbol_cooldowns_with_fallback_and_daily_ticker_cap():
    first = candidate("SPY", 30)
    other = candidate("QQQ", 35)
    assert choose([candidate("QQQ", 34)], [first]) == []
    assert choose([replace(other, symbol="SPY", strength=90), other], [first]) == [other]
    assert choose([candidate("SPY", 59)], [first]) == []
    second = candidate("SPY", 60)
    assert choose([second], [first]) == [second]
    assert choose([candidate("SPY", 90)], [first, second]) == []
