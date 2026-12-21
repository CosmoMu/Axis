"""Experimental next-five-minute SPY bias, independent of close and GEX models."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import isfinite
from typing import Literal

from app.services.flow_strategy import Bar
from app.services.spy_close import INTERVAL
from app.services.trading_calendar import ET


@dataclass(frozen=True, slots=True)
class Direction:
    asof: datetime
    until: datetime
    bias: Literal["偏多", "偏空", "中性"]
    low: float
    high: float


def forecast(bars: Sequence[Bar], stamp: datetime, close: datetime) -> Direction | None:
    """Use the last completed minute and the price exactly 1/3/5/15 minutes earlier."""
    stamp = stamp.astimezone(ET)
    ready = stamp.replace(hour=9, minute=45, second=0, microsecond=0)
    until = stamp + INTERVAL
    if (
        stamp.second
        or stamp.microsecond
        or stamp < ready
        or until > close
        or stamp.date() != close.astimezone(ET).date()
    ):
        return None
    # At 09:45 the session opening print replaces the absent 09:30 close.
    count = 15 if stamp == ready else 16
    if len(bars) < count:
        return None
    window = bars[-count:]
    for offset, bar in enumerate(reversed(window)):
        if bar.ts != stamp - timedelta(minutes=offset) or not (
            0 < bar.low <= bar.open <= bar.high
            and bar.low <= bar.close <= bar.high
            and isfinite(bar.high)
        ):
            return None
    price = window[-1].close
    base = window[0].open if len(window) == 15 else window[0].close
    recent = [window[-n - 1].close for n in (1, 3, 5)]
    if base < price < min(recent):
        bias = "偏多"
    elif base > price > max(recent):
        bias = "偏空"
    else:
        bias = "中性"
    return Direction(
        stamp, until, bias, min(b.low for b in window[-5:]), max(b.high for b in window[-5:])
    )
