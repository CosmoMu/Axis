"""Causality and state transitions of the private opening desk."""

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest

from app.services.flow_opening import classify_entry, opening_snapshot, previous_session
from app.services.flow_strategy import Bar
from app.services.trading_calendar import ET

START = datetime(2026, 12, 11, 9, 31, tzinfo=ET)
PREV = START - timedelta(days=1)
MINUTE = timedelta(minutes=1)
K1 = (100, 101, 99, 100.5)


def series(*groups, start=START):
    return [Bar(start + MINUTE * i, *groups[i // 5], 100) for i in range(5 * len(groups))]


def prior():
    return series(*([(95, 97, 93, 96.5)] * 78), start=PREV)


def snap(rows, prev=None):
    return opening_snapshot(rows, prev if prev is not None else prior(), rows[-1].ts)


def mirror(rows):
    return [
        Bar(b.ts, 200 - b.open, 200 - b.low, 200 - b.high, 200 - b.close, b.volume) for b in rows
    ]


def test_minute_replay_closes_only_five_minute_groups_and_preserves_history():
    rows = series(*([K1] * 7))
    rows[-1] = replace(rows[-1], high=150, close=141)
    assert snap(rows[:4]) is None
    for i in range(4, len(rows)):
        cut = rows[i].ts.astimezone(UTC) + timedelta(seconds=59)
        got = opening_snapshot(rows, prior(), cut)
        assert got == snap(rows[: i + 1])
        closed = (i + 1) // 5
        assert got["asof"] == rows[5 * closed - 1].ts.isoformat()
        assert len(got["bars"]) == closed
        assert got["opening_high"] == (101 if i >= 29 else None)
        assert got["opening_low"] == (99 if i >= 29 else None)
        assert got["bars"][-1]["high"] == (150 if i == len(rows) - 1 else 101)
        json.dumps(got, allow_nan=False)
    assert [snap(rows[:i])["phase"] for i in (5, 15, 30, 35)] == [
        "首根观察",
        "初步判断",
        "开盘定性",
        "盘中跟踪",
    ]


def test_no_stale_snapshot_on_bad_today_data():
    rows = series(K1, K1)
    assert opening_snapshot(rows[:-1], [], rows[-1].ts) is None
    assert snap(rows[1:]) is None
    assert snap(rows[:4] + rows[5:]) is None
    assert snap(rows[:1] + rows) is None
    assert snap([replace(rows[0], open=float("nan")), *rows[1:]]) is None
    assert snap(series(K1, start=START + timedelta(days=1))) is None
    assert opening_snapshot(rows, [], START + timedelta(days=3, minutes=5)) is None


def test_gap_uses_last_and_first_wicks_not_prior_close_or_day_extreme():
    prev = prior()
    prev[0] = replace(prev[0], high=105, low=89)
    rows = series(K1)
    s = snap(rows, prev)
    assert (s["prev_high"], s["prev_low"]) == (105, 89)
    assert (s["prev_last_high"], s["prev_last_low"]) == (97, 93)
    assert (s["k1_high"], s["k1_low"]) == (101, 99)
    assert (s["gap"], s["gap_high"], s["gap_low"], s["mid"]) == (1, 99, 97, 98)
    assert s["mid_state"] == "未触及中点"
    assert s["regime"] == "pending" and s["side"] == 0
    tail = snap(rows, prev[-5:])
    assert tail["mid"] == 98 and tail["prev_high"] is tail["prev_low"] is None


def test_no_gap_and_missing_history_are_distinct():
    rows = series(K1, K1)
    prev = prior()
    no_gap = snap(rows, [replace(b, high=99) for b in prev])
    assert no_gap["gap"] == 0
    assert no_gap["mid"] is no_gap["gap_low"] is no_gap["gap_high"] is None
    for missing in (
        [],
        prev[:-1],
        prev[-4:],
        [replace(b, ts=b.ts - timedelta(days=1)) for b in prev],
        [replace(b, volume=-1) for b in prev],
        rows,
    ):
        got = snap(rows, missing)
        assert got["gap"] is got["mid"] is None
        assert got["prev_high"] is got["prev_low"] is None
        assert got["up"] and got["down"]


def test_previous_market_session_holiday_and_early_close():
    friday = datetime(2026, 11, 27, 9, 31, tzinfo=ET)
    monday = datetime(2026, 11, 30, 9, 31, tzinfo=ET)
    assert previous_session(friday.date()) == date(2026, 11, 25)
    assert previous_session(monday.date()) == friday.date()
    prev = series(*([(95, 97, 93, 96.5)] * 42), start=friday)
    assert len(prev) == 210
    got = opening_snapshot(prev, [], friday.replace(hour=16, minute=0))
    assert got["asof"] == prev[-1].ts.isoformat()
    assert got["bars"][-1]["time"] == "13:00"
    extra = replace(prev[-1], ts=prev[-1].ts + MINUTE, high=150)
    got = snap(series(K1, start=monday), [*prev, extra])
    assert (got["prev_high"], got["mid"]) == (97, 98)


def test_midpoint_touch_reclaim_and_hold_are_different_observations():
    rows = series(
        K1,
        (100, 100.5, 98, 98.5),
        (98.5, 99, 97.5, 98),
        (98, 98, 97, 97.5),
        (97.5, 98.75, 97.5, 98.5),
        (98.5, 99.75, 98, 99.5),
    )
    assert [snap(rows[:n])["mid_state"] for n in range(5, 31, 5)] == [
        "未触及中点",
        "守住中点",
        "收在中点",
        "刚跌破中点",
        "刚收回中点",
        "守住中点",
    ]
    # The reclaim alone cannot reverse the established down leg.
    assert snap(rows[:25])["side"] == -1
    assert snap(rows)["regime"] == "reversal"
    assert snap(rows)["side"] == 1
    mirrored = snap(mirror(rows), mirror(prior()))
    assert (mirrored["gap"], mirrored["mid"], mirrored["side"]) == (-1, 102, -1)
    assert mirrored["regime"] == "reversal"


def test_range_requires_both_edges_to_fail_and_can_end_on_follow_through():
    rows = series(
        K1,
        (100, 102, 99.5, 100.25),
        (100, 100.25, 98.5, 99.75),
        (100, 102.25, 99.75, 102),
        (102, 103.5, 101.75, 103),
    )
    assert snap(rows[:10])["regime"] == "pending"
    assert classify_entry(snap(rows[:15]), "CALL") == "range"
    assert snap(rows[:20])["regime"] == "pending"
    assert snap(rows)["regime"] == "continuation"


@pytest.mark.parametrize("invert", [True, False])
def test_directional_context_lasts_until_anchor_is_lost(invert):
    rows = series(
        K1,
        (100, 102.25, 99.75, 102),
        (102, 104.25, 101.75, 104),
        (104, 105, 102.25, 102.5),
        (102.5, 103, 99.5, 100),
    )
    prev = prior()
    if invert:
        rows, prev = mirror(rows), mirror(prev)
    s = snap(rows[:15], prev)
    assert s["regime"] == "continuation"
    assert classify_entry(s, "PUT" if invert else "CALL") == "aligned"
    assert classify_entry(s, "CALL" if invert else "PUT") == "conflict"
    assert snap(rows[:20], prev)["regime"] == "continuation"
    assert snap(rows, prev)["regime"] == "pending"
    assert classify_entry(s, "unknown") == "neutral"
    assert classify_entry(None, "CALL") == "neutral"


def test_against_gap_two_directional_bodies_required():
    rows = series(K1, (100, 100, 98, 98.25), (98.25, 98.5, 97, 97.25))
    assert snap(rows[:10])["regime"] == "pending"
    assert snap(rows)["regime"] == "reversal"
    assert classify_entry(snap(rows), "PUT") == "aligned"
    weak = [replace(r, open=97.3) if i >= 10 else r for i, r in enumerate(rows)]
    assert snap(weak)["regime"] == "pending"


@pytest.mark.parametrize("invert", [False, True])
def test_preliminary_bias_does_not_leak_into_entry_filter(invert):
    rows = series(K1, (100, 100.5, 97.4, 97.6))
    prev = prior()
    if invert:
        rows, prev = mirror(rows), mirror(prev)
    info = snap(rows, prev)
    assert info["bias"] == (1 if invert else -1)
    assert ("偏多" if invert else "偏空") in info["headline"]
    assert info["side"] == 0
    assert info["regime"] == "pending"
    assert classify_entry(info, "CALL") == classify_entry(info, "PUT") == "neutral"
    assert snap(rows[:5], prev)["bias"] == 0
    # A close back through the gap midpoint loses that preliminary lean.
    assert snap(series(K1, (100, 100.5, 97.4, 98.5)))["bias"] == 0


def test_outside_bar_does_not_prove_two_rejections_and_breakout_resets_old_tests():
    outside = (100, 102, 98.6, 100)
    assert snap(series(K1, outside))["regime"] == "pending"
    rows = series(K1, outside, (100, 102.1, 99.9, 102), (102, 104, 101.9, 103.9), K1)
    assert snap(rows[:20])["side"] == 1
    assert snap(rows)["regime"] == "pending"


def test_first_midpoint_test_cannot_count_as_its_own_follow_through():
    rows = series(K1, (100, 100.95, 99.9, 100.8), (100.8, 102.9, 97.95, 102.8))
    assert snap(rows)["regime"] == "pending"
    assert snap(rows)["first_leg"] == 1
    assert snap(rows)["needs_half"]


@pytest.mark.parametrize("invert", [False, True])
def test_card_names_confirmation_price_failure_and_follow_through(invert):
    from app.bot.flow_opening import opening_card, opening_change

    rows = series(K1, (100, 100.1, 97.4, 97.6), (97.6, 97.65, 96, 96.2))
    prev = prior()
    if invert:
        rows, prev = mirror(rows), mirror(prev)
    one, two = snap(rows[:10], prev), snap(rows, prev)
    text = opening_card({"SPY": one})
    lines = text.fields[0].value
    assert ("看涨反转" if invert else "看跌反转") in lines
    assert ("看跌延续" if invert else "看涨延续") in lines
    assert ("高于 102.40" if invert else "低于 97.60") in lines
    assert ("不高于 102.00" if invert else "不低于 98.00") in lines
    assert "震荡" in text.fields[-1].value and "中点反转" in text.fields[-1].value
    confirmed = opening_change("SPY", two, one)
    assert "已确认" in confirmed.title
    assert "09:40" in confirmed.description and "09:45" in confirmed.description
    assert "确认依据" in confirmed.description and "失效条件" in confirmed.description
    assert ("不高于 101.00" if invert else "不低于 99.00") in confirmed.description
    assert "下一根" not in confirmed.description


def test_card_does_not_confuse_midpoint_reversal_with_full_breakout():
    from app.bot.flow_opening import opening_card

    rows = series(K1, (100, 100.5, 97.5, 98), (98, 98.8, 97.9, 98.7), (98.7, 100, 98.6, 99.9))
    got = snap(rows)
    assert got["side"] == 1 and got["anchor"] == got["mid"] == 98
    card = opening_card({"QQQ": got})
    assert "看涨中点反转" in card.fields[1].value
    assert "不高于 98.00" in card.fields[1].value
