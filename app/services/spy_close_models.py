"""Frozen SPY forecasts. Inputs end at the quoted minute, with no closing labels."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from math import isfinite

from app.market_intelligence.gex_explorer.models import GexSnapshot
from app.services.flow_strategy import Bar
from app.services.spy_close import INTERVAL, Estimate, estimate, remaining_move

VERSION = 2
# Dollar displacement weights in units of the estimated remaining move.
# Order: continuation relative to VWAP, volume node, 5/15m momentum,
# opening gap retention and location in the recent range. Negative = fade.
PRICE_WEIGHTS = {
    "spot": (0, 0, 0, 0, 0),
    "balance": (-0.07, -0.04, 0.08, 0.04, 0.04),
    "revert": (-0.13, -0.09, -0.03, -0.02, -0.03),
    "drive": (0.09, 0.04, 0.10, 0.03, 0.05),
    "gap": (0.02, 0, 0.04, 0.18, 0.04),
    "vwap": (0.10, 0, 0, 0, 0),
}
# Live-only: price model, share of its displacement, original GEX displacement,
# moving magnet and observed option participation. Never backfill from future chains.
LIVE_WEIGHTS = {
    "pin": ("revert", 0.25, 0.65, 0.10, 0.0),
    "fusion": ("balance", 0.55, 0.30, 0.10, 0.05),
    "activity": ("drive", 0.45, 0.20, 0.10, 0.25),
}
MODELS = (*PRICE_WEIGHTS, "original", *LIVE_WEIGHTS)
LABELS = {
    "spot": "现价基准",
    "balance": "均衡",
    "revert": "均值回归",
    "drive": "动量延续",
    "gap": "缺口结构",
    "vwap": "均价偏离",
    "original": "原版 GEX",
    "pin": "磁吸回归",
    "fusion": "综合结构",
    "activity": "期权活跃度",
}


@dataclass(frozen=True, slots=True)
class Forecasts:
    estimates: dict[str, Estimate]
    inputs: dict


def _clip(x: float) -> float:
    return max(-1.0, min(1.0, x))


def price_centers(
    rows: Sequence[Bar], close: datetime, prior_close: float | None
) -> tuple[dict[str, float], dict]:
    """Shared by replay and live. Caller validates contiguous RTH prefix."""
    spot = rows[-1].close
    move = remaining_move(rows, close)
    opening = rows[0].open
    # Approximate traded volume by typical price in $0.25 bins. No tick-level POC.
    profile = defaultdict(float)
    dollars = volume = 0.0
    for bar in rows:
        price = (bar.high + bar.low + bar.close) / 3
        dollars += bar.volume * price
        volume += bar.volume
        profile[round(price * 4) / 4] += bar.volume
    vwap = dollars / volume if volume else None
    node = max(profile, key=profile.get) if volume else None
    gap = None
    if prior_close is not None and isfinite(prior_close) and prior_close > 0:
        size = opening - prior_close
        # Gaps that lose their midpoint reverse the contribution.
        gap = _clip(abs(size) / move) * _clip((spot - (opening + prior_close) / 2) / move)
    tail = rows[-15:]
    high, low = max(b.high for b in tail), min(b.low for b in tail)
    location = (2 * spot - high - low) / (high - low) if high > low else 0
    momentum = 0.0
    if len(rows) >= 15:
        fast = spot - (rows[-6].close)
        slow = spot - (rows[-16].close if len(rows) > 15 else opening)
        if fast * slow > 0:
            momentum = _clip((fast + slow) / (2 * move))
    factors = (
        _clip((spot - vwap) / move) if vwap else 0,
        _clip((spot - node) / move) if node else 0,
        momentum,
        gap or 0,
        location,
    )
    centers = {
        key: round(spot + move * sum(a * b for a, b in zip(weights, factors, strict=True)), 2)
        for key, weights in PRICE_WEIGHTS.items()
    }
    return centers, {
        "vwap": vwap,
        "node": node,
        "momentum": momentum,
        "location": location,
        "prior_close": prior_close,
        "gap": gap,
        "move": move,
    }


def _changes(
    snapshot: GexSnapshot, volumes: dict, prior: dict
) -> tuple[float | None, float | None]:
    # Compare only consecutive observations of the same day and expiration.
    if prior.get("asof") != (snapshot.timestamp_et - INTERVAL).isoformat():
        return None, None
    before, now = prior.get("magnet"), snapshot.gamma_magnet
    shift = now - before if before and now else None
    # A raw call/put volume ratio cannot identify buyers. Measure the share of
    # new volume around ATM on unchanged strikes to confirm observed price action.
    matched = {}
    for key, pair in volumes.items():
        old = prior.get("volumes", {}).get(key)
        if old and pair[0] >= old[0] and pair[1] >= old[1]:
            matched[float(key)] = sum(pair) - sum(old)
    total = sum(matched.values())
    nearest = sorted((p.strike for p in snapshot.by_strike), key=lambda k: abs(k - snapshot.spot))[
        :3
    ]
    if len(matched) < 5 or not total or not set(nearest).issubset(matched):
        return shift, None
    return shift, sum(matched[k] for k in nearest) / total


def forecasts(
    bars: Sequence[Bar],
    snapshot: GexSnapshot,
    close: datetime,
    prior_close: float | None,
    volumes: dict,
    prior: dict,
) -> Forecasts:
    original = estimate(bars, snapshot, close)
    centers, factors = price_centers(bars, close, prior_close)
    shift, participation = _changes(snapshot, volumes, prior)
    move = factors["move"]
    spot = snapshot.spot
    width = (original.upper - original.lower) / 2
    drift = 0.30 * move * _clip((shift or 0) / move)
    flow = 0.30 * move * (participation or 0) * factors["momentum"]
    for key, (model, price, gamma, drift_weight, volume_weight) in LIVE_WEIGHTS.items():
        offset = price * (centers[model] - spot) + gamma * (original.center - spot)
        centers[key] = round(spot + offset + drift_weight * drift + volume_weight * flow, 2)
    estimates = {"original": original}
    for key, center in centers.items():
        reason = f"{LABELS[key]} · {snapshot.gamma_regime}"
        if snapshot.gamma_magnet:
            reason += f" · 磁吸位 ${snapshot.gamma_magnet:.2f}"
        estimates[key] = Estimate(
            center, round(center - width, 2), round(center + width, 2), reason
        )
    factors.update(magnet=snapshot.gamma_magnet, magnet_shift=shift, atm_share=participation)
    return Forecasts(estimates, factors)
