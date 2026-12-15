"""Pure shadow ranking for W1 signals. Scores are research heuristics, not probabilities.

Inputs are chronological, minute-end RTH bars and the W1 candidate's technical score.
Historical trade prints supply neither a two-sided book nor Greeks. Leave quote unset
in that case and compare scores together with coverage.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import isfinite, log1p
from statistics import fmean

from app.integrations.flow_quotes import MAX_ENTRY_SPREAD, MAX_SNAPSHOT_AGE, OptionQuote
from app.services.flow_strategy import Bar, Signal
from app.services.trading_calendar import ET

DEFAULT_WEIGHTS = {
    "technical": 40,
    "momentum": 15,
    "liquidity": 15,
    "greeks": 10,
    "reward_risk": 15,
    "market": 5,
}
_MINUTE = timedelta(minutes=1)


@dataclass(frozen=True, slots=True)
class CompositeScore:
    total: float | None
    components: dict[str, float | None]
    missing: tuple[str, ...]
    available_weight: float
    coverage: float


def _local(ts: datetime) -> datetime:
    return ts.astimezone(ET) if ts.tzinfo else ts.replace(tzinfo=ET)


def _window(bars: Sequence[Bar], end: datetime, n: int) -> Sequence[Bar]:
    """Only inspect a contiguous window through the close, even in full-session replay."""
    stop = bisect_right(bars, end, key=lambda bar: _local(bar.ts))
    if stop < n:
        return ()
    window = bars[stop - n : stop]
    for i, bar in enumerate(reversed(window)):
        if _local(bar.ts) != end - i * _MINUTE or not 0 < bar.close < float("inf"):
            return ()
    return window


def _momentum(bars: Sequence[Bar], end: datetime, sign: int) -> float | None:
    """Equal parts signed 5m price efficiency and current/prior-20 volume (2x caps)."""
    rows = _window(bars, end, 21)
    if not rows or any(not isfinite(b.volume) or b.volume < 0 for b in rows):
        return None
    baseline = fmean(b.volume for b in rows[:-1])
    if not baseline:
        return None
    path = sum(abs(rows[i].close - rows[i - 1].close) for i in range(-5, 0))
    efficiency = sign * (rows[-1].close - rows[-6].close) / path if path else 0
    return 25 * (1 + efficiency + min(2, rows[-1].volume / baseline))


def _market(
    market: Mapping[str, Sequence[Bar]], symbol: str | None, end: datetime, sign: int
) -> float | None:
    """Average 15m direction votes of available external equity benchmarks."""
    if symbol == "GLD":
        return None
    votes = []
    for index in ("SPY", "QQQ"):
        if index == symbol:
            continue
        rows = _window(market.get(index, ()), end, 16)
        if rows:
            change = sign * (rows[-1].close - rows[0].close)
            votes.append(100 if change > 0 else 0 if change < 0 else 50)
    return fmean(votes) if votes else None


def _reward_risk(signal: Signal, sign: int) -> float | None:
    """2R reaches 100. Both W1 families' fixed 1.5R plans therefore score 75."""
    if not all(isfinite(v) for v in (signal.reference, signal.stop, signal.target)):
        return None
    risk = sign * (signal.reference - signal.stop)
    reward = sign * (signal.target - signal.reference)
    if min(signal.reference, signal.stop, signal.target, risk, reward) <= 0:
        return 0.0
    return round(min(100.0, 50 * (reward / risk)), 10)


def _liquidity(book: OptionQuote) -> float | None:
    """Half midpoint spread quality and half mean observed log depth/activity."""
    size = None
    if book.bid_size is not None and book.ask_size is not None:
        size = min(book.bid_size, book.ask_size)
    activity = [
        log1p(min(value, cap)) / log1p(cap)
        for value, cap in ((size, 100), (book.volume, 10000), (book.open_interest, 10000))
        if value is not None and isfinite(value) and value >= 0
    ]
    if not activity:
        return None
    spread = 2 * (book.ask - book.bid) / (book.ask + book.bid)
    return 50 * (max(0, 1 - spread / float(MAX_ENTRY_SPREAD)) + fmean(activity))


def _greeks(book: OptionQuote, end: datetime, sign: int) -> float | None:
    """Equal parts delta near .45, low daily theta/mid and 3–7 days to expiration.

    Delta quality reaches zero .30 away from the center. Theta quality reaches
    zero at one full premium per day. Within FLOW's 1–7 DTE universe the DTE
    term ramps from one third at 1 DTE to full credit at 3 DTE.
    """
    if book.delta is None or not 0 < sign * book.delta <= 1:
        return None
    if book.theta is None or not isfinite(book.theta) or book.theta > 0:
        return None
    delta = max(0, 1 - abs(sign * book.delta - 0.45) / 0.30)
    theta = max(0, 1 + book.theta / ((book.bid + book.ask) / 2))
    days = (book.expiry - end.date()).days
    dte = min(1, days / 3) if 1 <= days <= 7 else 0
    return 100 * fmean((delta, theta, dte))


def score_composite(
    signal: Signal,
    bars: Sequence[Bar],
    *,
    technical: float,
    market: Mapping[str, Sequence[Bar]] | None = None,
    quote: OptionQuote | None = None,
    as_of: datetime | None = None,
    weights: Mapping[str, float] | None = None,
    symbol: str | None = None,
) -> CompositeScore:
    """Score completed bars through signal.ts using candidate.score(plan.profile).

    as_of is the decision time for the optional book, defaulting to the signal
    close. A later poll within that minute cannot advance either bar window.
    Pass symbol to check quote identity and exclude the underlying's own vote.
    Weight overrides replace named defaults. Normalize only over observed
    components, reporting coverage as a percentage of configured weight.
    """
    if signal.direction not in ("CALL", "PUT") or not 0 <= technical <= 100:
        raise ValueError("Invalid FLOW direction or technical score")
    configured = {**DEFAULT_WEIGHTS, **(weights or {})}
    if configured.keys() != DEFAULT_WEIGHTS.keys() or any(
        not isfinite(w) or w < 0 for w in configured.values()
    ):
        raise ValueError("Expected nonnegative finite FLOW component weights")
    full = sum(configured.values())
    if not full or not isfinite(full):
        raise ValueError("Invalid total FLOW weight")
    sign = 1 if signal.direction == "CALL" else -1
    end = _local(signal.ts)
    now = _local(as_of) if as_of else end
    if now < end:
        raise ValueError("Decision precedes FLOW signal")
    liquidity = greeks = None
    if quote is not None:
        stamp = _local(quote.timestamp)
        received = _local(quote.received_at) if quote.received_at else stamp
        if (
            now - MAX_SNAPSHOT_AGE <= stamp <= received <= now < end + _MINUTE
            and quote.side == signal.direction
            and (symbol is None or quote.symbol == symbol)
            and quote.expiry >= end.date()
            and 0 < quote.bid <= quote.ask < float("inf")
        ):
            liquidity = _liquidity(quote)
            greeks = _greeks(quote, end, sign)
    components = {
        "technical": technical,
        "momentum": _momentum(bars, end, sign),
        "liquidity": liquidity,
        "greeks": greeks,
        "reward_risk": _reward_risk(signal, sign),
        "market": _market(market or {}, symbol, end, sign),
    }
    missing = tuple(key for key, value in components.items() if value is None)
    available = sum(w for key, w in configured.items() if key not in missing)
    total = None
    if available:
        total = sum(
            value * (configured[key] / available)
            for key, value in components.items()
            if value is not None
        )
        # Avoid floating point noise at a shadow threshold such as exactly 80.
        total = round(total, 10)
    coverage = round(100 * (available / full), 10)
    return CompositeScore(total, components, missing, available, coverage)
