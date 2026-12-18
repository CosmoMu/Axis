"""A bounded, observational SPY close estimate. Never an input to order decisions."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import isfinite, sqrt
from statistics import fmean

from app.market_intelligence.gex_explorer.engine import DEFAULT_REGIME_THRESHOLDS
from app.market_intelligence.gex_explorer.models import GexSnapshot
from app.services.flow_strategy import Bar, _close, _sessions
from app.services.trading_calendar import ET

INTERVAL = timedelta(minutes=5)


@dataclass(frozen=True, slots=True)
class Estimate:
    center: float
    lower: float
    upper: float
    reason: str


def cycle(now: datetime, close: datetime) -> datetime | None:
    """Use completed five-minute boundaries, including on half days."""
    now = now.astimezone(ET)
    slot = now.replace(minute=now.minute // 5 * 5, second=0, microsecond=0)
    if slot.replace(hour=9, minute=35) <= slot < close and _close(slot.date()) == close:
        return slot
    return None


def remaining_move(rows: Sequence[Bar], close: datetime) -> float:
    # Use intraday returns only, excluding the overnight gap. Blend recent
    # variance with the full session so a quiet patch cannot erase earlier risk.
    spot, stamp = rows[-1].close, rows[-1].ts
    prices = [rows[0].open, *(b.close for b in rows)]
    squares = [(b / a - 1) ** 2 for a, b in zip(prices[:-1], prices[1:], strict=True)]
    minutes = (close - stamp).total_seconds() / 60
    move = spot * sqrt(minutes * (0.6 * fmean(squares[-30:]) + 0.4 * fmean(squares)))
    if not 0.01 <= move < spot / 2:
        raise ValueError("Insufficient or implausible SPY variation")
    return move


def estimate(bars: Sequence[Bar], snapshot: GexSnapshot, close: datetime) -> Estimate:
    stamp = snapshot.timestamp_et.astimezone(ET)
    spot = snapshot.spot
    ratio = snapshot.normalized_net_gex
    if (
        cycle(stamp, close) is None
        or stamp.second
        or stamp.microsecond
        or snapshot.ticker != "SPY"
        or len(snapshot.expirations) != 1
        or snapshot.expirations[0].expiration != stamp.date()
        or snapshot.exposure_basis != "open_interest"
        or not 0 < snapshot.total_abs_gex < float("inf")
        or not isfinite(snapshot.net_gex)
        or not -1 <= ratio <= 1
    ):
        raise ValueError("Invalid SPY session or exposure")
    rows = _sessions(bars, complete=False).get(stamp.date(), [])
    if len(rows) < 5 or len(rows) != len(bars) or rows[-1].ts != stamp or rows[-1].close != spot:
        raise ValueError("Incomplete or misaligned SPY bars")

    move = remaining_move(rows, close)
    prices = [rows[0].open, *(b.close for b in rows)]
    # The sign convention is a proxy. It changes dispersion, not direction.
    strong, positive, negative, _ = DEFAULT_REGIME_THRESHOLDS
    strength = min(1.0, abs(ratio) / strong)
    width, tilt = move, 0.0
    reason = "正负力量接近，估计以现价为中心。"
    if ratio >= positive:
        width *= 1 - 0.15 * strength
        magnet = snapshot.gamma_magnet
        reason = "正 Gamma，区间略收窄，附近没有明确磁吸位。"
        if (
            magnet
            and abs(magnet - spot) <= move
            and any(p.strike == magnet and p.net_gex > 0 for p in snapshot.by_strike)
        ):
            tilt = (magnet - spot) * 0.35 * strength
            reason = f"正 Gamma，估计向磁吸位 ${magnet:.2f} 小幅靠拢。"
    elif ratio <= negative:
        width *= 1 + 0.25 * strength
        reason = "负 Gamma，放宽区间，方向暂不明确。"
        if len(rows) >= 15:
            fast, slow = spot - prices[-6], spot - prices[-16]
            if fast * slow > 0:
                tilt = (fast + slow) * 0.15 * strength
                side = "上" if tilt > 0 else "下"
                reason = f"负 Gamma，5 和 15 分钟同向，估计略偏{side}。"

    center = spot + max(-0.30 * move, min(0.30 * move, tilt))
    return Estimate(round(center, 2), round(center - width, 2), round(center + width, 2), reason)
