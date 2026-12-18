"""Underlying price references for the private account mirror, independent of FLOW entries."""

from __future__ import annotations

from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal
from math import isfinite
from statistics import median

from app.services.flow_strategy import Bar, _close
from app.services.trading_calendar import ET

_CENT = Decimal("0.01")
_MINUTE = timedelta(minutes=1)


def _valid_window(bars: tuple[Bar, ...]) -> bool:
    """Require consecutive minute ends aligned to complete five-minute RTH blocks."""
    if not bars or len(bars) % 5 or any(b.ts.tzinfo is None for b in bars):
        return False
    end = bars[-1].ts.astimezone(ET)
    if end.minute % 5 or end.second or end.microsecond:
        return False
    try:
        close = _close(end.date())
    except ValueError:  # Outside the configured exchange calendar
        return False
    start = end - len(bars) * _MINUTE
    if not close or start < end.replace(hour=9, minute=30) or end > close:
        return False
    return all(
        b.ts == start + i * _MINUTE
        and all(isfinite(v) for v in (b.open, b.high, b.low, b.close, b.volume))
        and 0 < b.low <= min(b.open, b.close) <= max(b.open, b.close) <= b.high
        and b.volume >= 0
        for i, b in enumerate(bars, 1)
    )


def levels(
    bars: tuple[Bar, ...], spot: Decimal, strike: Decimal | None = None
) -> tuple[list[str], list[str]]:
    """Return up to three levels per side, nearest first. No extrapolated targets.

    The quote adapter checks the requested end time. A contiguous trailing sample
    can provide local extremes, but only a prefix from 09:31 ET can provide the
    opening range, session extremes and volume-weighted typical price.
    """
    if not spot.is_finite() or spot <= 0 or not _valid_window(bars):
        return [], []

    blocks = [bars[i : i + 5] for i in range(0, len(bars), 5)]
    highs = [max(b.high for b in block) for block in blocks]
    lows = [min(b.low for b in block) for block in blocks]
    candidates = [highs[-1], lows[-1]]
    # Only local extrema confirmed by a completed block on either side, last hour.
    for i in range(max(1, len(blocks) - 12), len(blocks) - 1):
        if highs[i - 1] < highs[i] >= highs[i + 1]:
            candidates.append(highs[i])
        if lows[i - 1] > lows[i] <= lows[i + 1]:
            candidates.append(lows[i])

    first = bars[0].ts.astimezone(ET)
    if (first.hour, first.minute) == (9, 31):
        candidates.extend((max(highs), min(lows)))
        if len(blocks) >= 3:
            candidates.extend((max(highs[:3]), min(lows[:3])))
        volume = sum(b.volume for b in bars)
        if volume > 0:
            turnover = sum((b.high + b.low + b.close) * b.volume for b in bars)
            candidates.append(turnover / (3 * volume))

    prices = {Decimal(str(x)).quantize(_CENT, ROUND_HALF_UP) for x in candidates}
    typical = median(
        Decimal(str(high)) - Decimal(str(low))
        for high, low in zip(highs[-6:], lows[-6:], strict=True)
    )
    if (
        strike is not None
        and strike.is_finite()
        and strike > 0
        and abs(strike - spot) <= min(typical * 2, spot * Decimal("0.02"))
    ):
        prices.add(strike.quantize(_CENT, ROUND_HALF_UP))

    # Avoid multiple alerts at nearly identical prices. Keep an actual candidate
    # rather than averaging the cluster into a price that never traded.
    gap = max(_CENT, typical / 10)
    ref = spot.quantize(_CENT, ROUND_HALF_UP)
    upper, lower = [], []
    for price in sorted(prices, key=lambda x: abs(x - ref)):
        if price <= 0 or price == ref:
            continue
        side = upper if price > ref else lower
        if len(side) < 3 and (not side or abs(price - side[-1]) >= gap):
            side.append(price)
    return [str(x) for x in upper], [str(x) for x in lower]
