from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.services.flow_strategy import Bar
from app.services.position_levels import levels
from app.services.trading_calendar import ET

OPEN = datetime(2026, 12, 18, 9, 30, tzinfo=ET)


def window(*extremes, start=OPEN, volume=0.0):
    return tuple(
        Bar(start + timedelta(minutes=5 * i + j), mid, high, low, mid, volume)
        for i, (high, low) in enumerate(extremes)
        for mid in [(low + high) / 2]
        for j in range(1, 6)
    )


def test_levels_include_confirmed_pivots_latest_block_and_session_extremes():
    bars = window((110, 90), (102, 98), (105, 95), (103, 97), (101, 99))
    assert levels(bars, Decimal(100)) == (
        ["101.00", "105.00", "110.00"],
        ["99.00", "95.00", "90.00"],
    )
    utc = tuple(replace(b, ts=b.ts.astimezone(UTC)) for b in bars)
    assert levels(utc, Decimal(100)) == levels(bars, Decimal(100))


def test_opening_range_and_nearby_strike_no_extrapolation():
    bars = window((104, 96), (102, 98), (102, 98), (106, 94))
    assert levels(bars, Decimal(100), Decimal(101)) == (
        ["101.00", "104.00", "106.00"],
        ["96.00", "94.00"],
    )
    assert levels(bars, Decimal(100), Decimal(150)) == levels(bars, Decimal(100))
    assert levels(bars, Decimal(100), Decimal("NaN")) == levels(bars, Decimal(100))


def test_vwap_only_with_volume_and_from_open():
    bars = window((104, 100), (102, 98))
    bars = tuple(replace(b, volume=3 if i < 5 else 1) for i, b in enumerate(bars))
    assert levels(bars, Decimal(101)) == (["101.50", "102.00", "104.00"], ["98.00"])
    later = tuple(replace(b, ts=b.ts + timedelta(minutes=40)) for b in bars)
    assert levels(later, Decimal(101)) == (["102.00"], ["98.00"])


def test_tail_only_rounds_half_up_and_rejects_distant_strike():
    bars = window((101.005, 98.992), start=OPEN + timedelta(hours=1), volume=100)
    assert levels(bars, Decimal(100), Decimal("97.5")) == (["101.01"], ["98.99"])
    flat = window((100, 100))
    assert levels(flat, Decimal("100.001"), Decimal(100)) == ([], [])


def test_cluster_keeps_one_observed_price_no_synthetic_midpoint():
    bars = window((101.05, 98.95), (101, 99))
    assert levels(bars, Decimal(100)) == (["101.00"], ["99.00"])


@pytest.mark.parametrize("bad", [Decimal("NaN"), Decimal(0), Decimal(-1)])
def test_invalid_spot(bad):
    assert levels(window((102, 98)), bad) == ([], [])


def test_missing_minutes_stale_prefix_bad_data_and_outside_session_are_rejected():
    bars = window((102, 98), (103, 99))
    for rows in [
        (),
        bars[:-1],
        bars[:4] + bars[5:] + bars[-1:],
        bars[:4] + bars[5:] + (replace(bars[-1], ts=bars[-1].ts + timedelta(minutes=5)),),
        bars[:5] + tuple(replace(b, ts=b.ts + timedelta(minutes=5)) for b in bars[5:]),
        tuple(replace(b, ts=b.ts.replace(tzinfo=None)) for b in bars),
        tuple(replace(b, ts=b.ts + timedelta(seconds=1)) for b in bars),
        window((102, 98), start=OPEN + timedelta(minutes=1)),
        window((102, 98), start=OPEN - timedelta(minutes=5)),
        window((102, 98), start=OPEN + timedelta(days=1)),
        window((102, 98), start=datetime(2026, 11, 27, 13, tzinfo=ET)),
        (replace(bars[0], volume=float("nan")), *bars[1:]),
        (replace(bars[0], high=97), *bars[1:]),
    ]:
        assert levels(rows, Decimal(100), Decimal(101)) == ([], [])
