"""FLOW minute-close setups and deterministic underlying-only paper simulation.

Bar timestamps mark the *end* of regular session minutes. CALL/PUT indicate
direction only. P&L is for shares and never an estimate of option returns.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from functools import lru_cache
from math import floor, isfinite, sqrt
from statistics import mean, stdev
from typing import Any

from app.services.trading_calendar import ET, TradingCalendarService

LABELS = {
    "orb": "开盘区间突破回踩",
    "vwap": "均价线趋势回踩",
    "sweep": "流动性扫单反转",
    "trend": "区间突破趋势延续",
}
STRATEGIES = tuple(LABELS)
MAX_TRADES = 3
MAX_LOSSES = 2
COOLDOWN_MINUTES = 15
NOTIONAL = 10_000
FEE_PER_SIDE = 2.0
SLIPPAGE_BPS = 1.0
_MINUTE = timedelta(minutes=1)


def _cost(shares: int, entry: float, exit_price: float) -> float:
    return 2 * FEE_PER_SIDE + SLIPPAGE_BPS / 10000 * shares * (entry + exit_price)


@dataclass(frozen=True, slots=True)
class Bar:
    ts: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass(frozen=True, slots=True)
class Signal:
    strategy: str
    ts: datetime
    direction: str
    reference: float
    stop: float
    target: float
    max_minutes: int
    reason: str


@dataclass(frozen=True, slots=True)
class Trade:
    signal: Signal
    entry_ts: datetime
    exit_ts: datetime
    entry: float
    exit: float
    shares: int
    net: float
    r: float
    reason: str


@lru_cache(maxsize=1024)
def _close(day: date) -> datetime | None:
    calendar = TradingCalendarService()
    if not calendar.is_trading_day(day):
        return None
    return calendar.session_close(day).astimezone(ET)


def _sessions(bars: Sequence[Bar], *, complete: bool) -> dict[date, list[Bar]]:
    sessions: dict[date, list[Bar]] = defaultdict(list)
    for bar in bars:
        ts = bar.ts.astimezone(ET) if bar.ts.tzinfo else bar.ts.replace(tzinfo=ET)
        end = _close(ts.date())
        if end and end.replace(hour=9, minute=30) < ts <= end:
            sessions[ts.date()].append(replace(bar, ts=ts))
    good = {}
    for day, rows in sessions.items():
        if complete and rows[-1].ts != _close(day):
            continue
        expected = rows[0].ts.replace(hour=9, minute=31, second=0, microsecond=0)
        for b in rows:
            if (
                b.ts != expected
                or not all(isfinite(x) for x in (b.open, b.high, b.low, b.close, b.volume))
                or not (0 < b.low <= min(b.open, b.close) <= max(b.open, b.close) <= b.high)
                or b.volume < 0
            ):
                break
            expected += _MINUTE
        else:
            good[day] = rows
    return good


def equity_cost_ok(price: float, risk: float) -> bool:
    """Original share-based hurdle, not a cost model for another instrument."""
    size = floor(NOTIONAL / price)
    return _cost(size, price, price) <= 0.15 * risk * size


def _signals(
    rows: Sequence[Bar], strategy: str, *, require_equity_cost: bool = True
) -> Iterator[tuple[int, Signal]]:
    if strategy not in STRATEGIES:
        raise ValueError(f"Unknown FLOW strategy: {strategy}")
    if len(rows) < 21:
        return
    opening_high = max(b.high for b in rows[:15])
    opening_low = min(b.low for b in rows[:15])
    ema9 = ema21 = previous = rows[0].open
    volume = turnover = 0.0
    vwaps, ranges = [], []
    for i, b in enumerate(rows):
        price = b.close
        ema9 += (price - ema9) * 2 / 10
        ema21 += (price - ema21) * 2 / 22
        volume += b.volume
        turnover += (b.high + b.low + price) / 3 * b.volume
        vwap = turnover / volume if volume else price
        vwaps.append(vwap)
        ranges.append(max(b.high, previous) - min(b.low, previous))
        previous = price
        minute = b.ts.hour * 60 + b.ts.minute
        if i < 20 or not (591 <= minute <= 690 or 810 <= minute <= 920) or not b.volume:
            continue
        # Distance and breakout thresholds use only the 14 preceding minutes.
        atr = sum(ranges[i - 14 : i]) / 14
        if atr <= 0 or abs(price - b.open) < 0.2 * atr:
            continue
        sign = 1 if price > b.open else -1
        edge = b.low if sign == 1 else b.high
        if strategy == "orb":
            level = opening_high if sign == 1 else opening_low
            if (
                not all(sign * (x.close - level) > 0 for x in rows[i - 2 : i])
                or not (-0.5 * atr <= sign * (edge - level) <= 0.1 * atr)
                or sign * (price - level) < 0.2 * atr
                or sign * (price - vwap) <= 0
            ):
                continue
            reason = f"开盘后 15 分钟区间边界 {level:.2f} 突破后回踩确认"
        elif strategy == "vwap":
            if (
                sign * (ema9 - ema21) <= 0
                or sign * (vwap - vwaps[i - 5]) <= 0
                or sign * (rows[i - 1].close - vwaps[i - 1]) <= 0
                or not (-0.5 * atr <= sign * (edge - vwap) <= 0.1 * atr)
                or sign * (price - vwap) < 0.2 * atr
            ):
                continue
            reason = f"日内成交量加权均价 {vwap:.2f} 回踩确认，均线方向一致"
        elif strategy == "sweep":
            prior = rows[i - 20 : i]
            level = min(x.low for x in prior) if sign == 1 else max(x.high for x in prior)
            if (
                sign * (edge - level) > -0.1 * atr
                or sign * (price - level) < 0.2 * atr
                or sign * (price - (b.high + b.low) / 2) <= 0
            ):
                continue
            reason = f"扫过前 20 分钟极值 {level:.2f} 后收回区间"
        else:
            prior = rows[i - 20 : i]
            level = max(x.high for x in prior) if sign == 1 else min(x.low for x in prior)
            if (
                sign * (price - level) < 0.1 * atr
                or sign * (ema9 - ema21) <= 0
                or sign * (price - vwap) <= 0
                or sign * (vwap - vwaps[i - 5]) <= 0
            ):
                continue
            reason = f"收盘突破前 20 分钟边界 {level:.2f}，均线与日内均价方向一致"
        if strategy == "trend":
            recent = rows[i - 4 : i + 1]
            swing = min(x.low for x in recent) if sign == 1 else max(x.high for x in recent)
            risk = max(2.5 * atr, abs(price - swing) + 0.2 * atr)
            if risk > 5 * atr or (require_equity_cost and not equity_cost_ok(price, risk)):
                continue
        else:
            risk = max(1.25 * atr, abs(price - edge) + 0.1 * atr)
            if risk > 2.5 * atr:
                continue
        if min(price - sign * risk, price + sign * 1.5 * risk) <= 0:
            continue
        yield (
            i,
            Signal(
                strategy=strategy,
                ts=b.ts,
                direction="CALL" if sign == 1 else "PUT",
                reference=price,
                stop=price - sign * risk,
                target=price + sign * risk * 1.5,
                max_minutes={"sweep": 10, "trend": 40}.get(strategy, 20),
                reason=reason,
            ),
        )


def detect(
    bars: Sequence[Bar], strategy: str, *, require_equity_cost: bool = True
) -> Signal | None:
    """Latest setup, excluding any position/cooldown checks by the caller."""
    if not bars:
        return None
    ts = bars[-1].ts
    ts = ts.astimezone(ET) if ts.tzinfo else ts.replace(tzinfo=ET)
    rows = _sessions(bars, complete=False).get(ts.date())
    if not rows or rows[-1].ts != ts:
        return None
    candidates = _signals(rows, strategy, require_equity_cost=require_equity_cost)
    return next((s for i, s in candidates if i == len(rows) - 1), None)


def exit_check(signal: Signal, b: Bar) -> tuple[float, str] | None:
    """First touch; gaps through stops fill at open, ties favor the stop."""
    long = signal.direction == "CALL"
    stop_hit = b.low <= signal.stop if long else b.high >= signal.stop
    target_hit = b.high >= signal.target if long else b.low <= signal.target
    if stop_hit:
        return (min if long else max)(b.open, signal.stop), "SL"
    if target_hit:
        return signal.target, "TP"
    if b.ts >= signal.ts + _MINUTE * signal.max_minutes:
        return b.close, "TIME"
    if b.ts == _close(b.ts.date()):
        return b.close, "CLOSE"
    return None


def _replay_session(rows: Sequence[Bar], strategy: str) -> Iterator[Trade]:
    eligible = rows[0].ts
    count = losses = 0
    for i, signal in _signals(rows, strategy):
        if signal.ts < eligible or i + 1 >= len(rows):
            continue
        entry = rows[i + 1].open
        shares = floor(NOTIONAL / entry)
        if not shares or (entry - signal.stop) * (entry - signal.target) >= 0:
            continue
        for b in rows[i + 1 : i + 1 + signal.max_minutes]:
            result = exit_check(signal, b)
            if result:
                break
        else:
            # An unfinished trade in a partial session is not a simulated exit.
            return
        price, reason = result
        sign = 1 if signal.direction == "CALL" else -1
        cost = _cost(shares, entry, price)
        net = sign * (price - entry) * shares - cost
        risk = shares * abs(entry - signal.stop)
        yield Trade(signal, signal.ts, b.ts, entry, price, shares, net, net / risk, reason)
        eligible = b.ts + COOLDOWN_MINUTES * _MINUTE
        count += 1
        losses += int(net < 0)
        if count >= MAX_TRADES or losses >= MAX_LOSSES:
            return


def replay(bars: Sequence[Bar], strategy: str) -> list[Trade]:
    """One ticker, any number of ordered ET sessions. No option premium model."""
    sessions = _sessions(bars, complete=False)
    return [trade for day in sorted(sessions) for trade in _replay_session(sessions[day], strategy)]


def _metrics(trades: Sequence[Trade]) -> dict[str, Any]:
    n = len(trades)
    gains = sum(max(0, t.net) for t in trades)
    loss = sum(max(0, -t.net) for t in trades)
    wins = sum(t.net > 0 for t in trades)
    balance = high = drawdown = 0.0
    for trade in trades:
        balance += trade.net
        high = max(high, balance)
        drawdown = max(drawdown, high - balance)
    return {
        "trades": n,
        "wins": wins,
        "win_rate": round(100 * wins / n, 2) if n else None,
        "net": round(balance, 2),
        "profit_factor": round(gains / loss, 3) if loss else None,
        "max_drawdown": round(drawdown, 2),
        "expectancy": round(balance / n, 2) if n else None,
        "total_r": round(sum(t.r for t in trades), 2),
    }


def compare(data: Mapping[str, Sequence[Bar]]) -> dict[str, Any]:
    """Chronological holdout shared by all tickers, not a pooled random split."""
    by_symbol = {k: _sessions(v, complete=True) for k, v in sorted(data.items())}
    days = sorted({d for sessions in by_symbol.values() for d in sessions})
    if len(days) < 2:
        raise ValueError("Need at least two complete market sessions")
    limit = max(1, len(days) * 7 // 10)
    split = days[limit]
    reports = {}
    for key in STRATEGIES:
        trades = sorted(
            (
                t
                for sessions in by_symbol.values()
                for v in sessions.values()
                for t in _replay_session(v, key)
            ),
            key=lambda t: t.exit_ts,
        )
        train = [t for t in trades if t.entry_ts.date() < split]
        test = trades[len(train) :]
        daily = dict.fromkeys(days[:limit], 0.0)
        for t in train:
            daily[t.entry_ts.date()] += t.r
        score = mean(daily.values())
        if limit > 1:
            score -= stdev(daily.values()) / sqrt(limit)
        reports[key] = {
            "train": _metrics(train),
            "test": _metrics(test),
            "all": _metrics(trades),
            "train_score": round(score, 6),
        }
    eligible = [key for key in STRATEGIES if reports[key]["train"]["trades"] >= 30]
    candidates = eligible or [key for key in STRATEGIES if reports[key]["train"]["trades"]]
    return {
        "winner": max(candidates, key=lambda k: reports[k]["train_score"], default=None),
        "start": days[0].isoformat(),
        "end": days[-1].isoformat(),
        "split": split.isoformat(),
        "sessions": len(days),
        "complete_by_symbol": {s: len(v) for s, v in by_symbol.items()},
        "strategies": reports,
    }
