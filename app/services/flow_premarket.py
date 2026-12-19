"""Conditional levels for Market Pulse. No signal, order or portfolio inputs."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from math import isfinite

from app.integrations.flow_premarket import MarketInput
from app.market_intelligence.stock_analyst.indicators import (
    average_true_range,
    confirmed_pivot_levels,
)
from app.services.flow_opening import previous_session
from app.services.trading_calendar import ET

SYMBOLS = ("SPX", "SPY", "QQQ")


@dataclass(frozen=True, slots=True)
class Plan:
    prior: float
    reference: float
    pre_at: datetime | None
    up: tuple[float, ...]
    down: tuple[float, ...]


def _path(reference: float, levels: set[float], atr: float, sign: int) -> tuple[float, ...]:
    # Prefer nearby structure. If price has moved beyond it, project from the last level.
    cursor = round(reference, 2)
    path = []
    ordered = sorted({round(x, 2) for x in levels}, reverse=sign < 0)
    for i, level in enumerate(ordered):
        distance = sign * (level - cursor)
        if distance < max(0.01, atr * (0.16 if path else 0.06)):
            continue
        if distance > 0.75 * atr:
            break
        # Require a break of the far edge of a cluster, including the previous
        # high/low when a calculated pivot is only a few cents inside it.
        cursor = level
        for neighbor in ordered[i + 1 :]:
            if sign * (neighbor - level) >= 0.16 * atr:
                break
            cursor = neighbor
        path.append(cursor)
        if len(path) == 3:
            break
    while len(path) < 3:
        cursor = round(cursor + sign * atr * 0.35, 2)
        if cursor <= 0:
            break
        path.append(cursor)
    return tuple(path)


def plan(symbol: str, data: MarketInput, now: datetime) -> Plan | None:
    """All three numbers on each side are conditional levels, never observed fills."""
    bars = data.bars
    now = now.astimezone(ET)
    if symbol not in SYMBOLS or not 5 <= len(bars) <= 20:
        return None
    expected = previous_session(now.date())
    for bar in reversed(bars):
        if not (
            bar.day == expected
            and all(isfinite(v) for v in (bar.high, bar.low, bar.close))
            and 0 < bar.low <= bar.close <= bar.high
        ):
            return None
        expected = previous_session(expected)
    last = bars[-1]
    price, stamp = last.close, None
    if (
        symbol != "SPX"
        and data.pre_at is not None
        and data.pre_at.utcoffset() is not None
        and data.pre_price is not None
        and isfinite(data.pre_price)
        and data.pre_price > 0
        and timedelta(0) <= now - data.pre_at <= timedelta(minutes=5)
    ):
        price, stamp = data.pre_price, data.pre_at.astimezone(ET)

    highs, lows, closes = (tuple(getattr(b, key) for b in bars) for key in ("high", "low", "close"))
    atr = average_true_range(highs, lows, closes, period=min(14, len(bars) - 1))
    if not 0.05 <= atr < price / 3:
        return None
    pivot = (last.high + last.low + last.close) / 3
    width = last.high - last.low
    levels = {
        last.high,
        last.low,
        last.close,
        pivot,
        2 * pivot - last.low,
        2 * pivot - last.high,
        pivot + width,
        pivot - width,
        max(highs[-5:]),
        min(lows[-5:]),
        max(highs),
        min(lows),
    }
    pivots = confirmed_pivot_levels(bars, period=2)
    for level in (
        pivots.resistance,
        pivots.support,
        pivots.previous_resistance,
        pivots.previous_support,
    ):
        if level is not None:
            levels.add(level)
    return Plan(
        last.close, price, stamp, _path(price, levels, atr, 1), _path(price, levels, atr, -1)
    )
