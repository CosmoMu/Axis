"""Causal intraday paper strategies. Inputs are completed, regular-session bars only."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from statistics import fmean, pstdev

from app.services.flow_strategy import Bar, Signal, _sessions, _signals, equity_cost_ok
from app.services.trading_calendar import ET

VERSION = "W1"
MIN_BREAKOUT_VOLUME = 1.25
FAMILIES = {
    "trend": "区间突破",
    "first": "开盘区间首破",
    "orb": "开盘突破回踩",
    "vwap": "均价线回踩",
    "reclaim": "顺势刺破收回",
    "sweep": "扫单反转",
}
FACTORS = (
    "小时方向",
    "15分方向",
    "5分方向",
    "1分强收",
    "目标空间",
    "位置重合",
    "相对放量",
    "布林扩张",
    "CCI动量",
    "价格效率",
)
WEIGHTS = {
    "equal": (10, 10, 10, 10, 10, 10, 10, 10, 10, 10),
    "structure": (20, 15, 10, 10, 15, 15, 5, 3, 2, 5),
    "impulse": (5, 10, 10, 15, 5, 5, 10, 15, 15, 10),
    "reaction": (5, 5, 5, 20, 15, 20, 10, 5, 5, 10),
    "volume": (10, 10, 10, 10, 5, 5, 25, 5, 10, 10),
}


@dataclass(frozen=True)
class Plan:
    family: str
    profile: str
    minimum: int
    hold: int

    def __post_init__(self):
        if (
            self.family not in FAMILIES
            or self.profile not in WEIGHTS
            or self.minimum not in (65, 80)
            or self.hold not in (10, 15)
        ):
            raise ValueError("Unknown weighted simulation plan")

    @property
    def key(self) -> str:
        return f"{VERSION}/{self.family}/{self.profile}/{self.minimum}/{self.hold}"

    @property
    def label(self) -> str:
        return f"{VERSION} · {FAMILIES[self.family]} · {self.minimum} 分起 · {self.hold} 分钟"


ACTIVE = Plan("first", "impulse", 65, 15)  # frozen selection for private simulation
TREND = Plan("trend", "impulse", 65, 15)  # independent owner-only option simulation


@dataclass(frozen=True)
class Candidate:
    index: int
    signal: Signal
    flags: tuple[bool, ...]

    def score(self, profile: str) -> int:
        return sum(w for w, ok in zip(WEIGHTS[profile], self.flags, strict=True) if ok)

    def qualified(self, plan: Plan) -> Signal | None:
        score = self.score(plan.profile)
        if score < plan.minimum:
            return None
        matches = sorted(
            (
                (w, label)
                for w, label, ok in zip(WEIGHTS[plan.profile], FACTORS, self.flags, strict=True)
                if ok
            ),
            key=lambda pair: -pair[0],
        )
        strength = "、".join(name for _, name in matches[:3])
        return replace(
            self.signal,
            strategy=plan.family,
            max_minutes=plan.hold,
            reason=f"{VERSION} · {FAMILIES[plan.family]} · 匹配 {score}/100"
            f"（门槛 {plan.minimum}）\n"
            f"{self.signal.reason}\n主要依据 · {strength}",
        )


def _atr(rows: Sequence[Bar], i: int) -> float:
    return fmean(
        max(rows[k].high, rows[k - 1].close) - min(rows[k].low, rows[k - 1].close)
        for k in range(i - 14, i)
    )


def _reclaims(rows: Sequence[Bar]) -> Iterator[tuple[int, Signal]]:
    for i in range(60, len(rows)):
        b = rows[i]
        minute = b.ts.hour * 60 + b.ts.minute
        if not (591 <= minute <= 690 or 810 <= minute <= 920) or b.volume <= 0:
            continue
        drift = rows[i - 1].close - rows[i - 60].open
        if not drift:
            continue
        d = 1 if drift > 0 else -1
        j = i // 15 * 15
        last = rows[j - 15 : j]
        level = min(r.low for r in last) if d > 0 else max(r.high for r in last)
        edge = b.low if d > 0 else b.high
        if d * (edge - level) >= 0 or d * (b.close - level) <= 0:
            continue
        atr = _atr(rows, i)
        risk = abs(b.close - edge) + 0.2 * atr
        stop = b.close - d * risk
        target = b.close + 2 * d * risk
        if atr <= 0 or risk > 5 * atr or min(stop, target) <= 0:
            continue
        yield (
            i,
            Signal(
                "reclaim",
                b.ts,
                "CALL" if d > 0 else "PUT",
                b.close,
                stop,
                target,
                15,
                f"顺过去 60 分钟方向，刺破后收回 15 分钟边界 {level:.2f}",
            ),
        )


def _features(rows: Sequence[Bar], i: int, signal: Signal) -> tuple[bool, ...]:
    """Do not impute missing history, CVD, depth or order flow."""
    d = 1 if signal.direction == "CALL" else -1
    b = rows[i]
    price = b.close
    span = b.high - b.low
    risk = abs(price - signal.stop)
    atr = _atr(rows, i)

    def aligned(n):
        end = (i + 1) // n * n
        return end >= n and d * (rows[end - 1].close - rows[end - n].open) > 0

    def bands(j):
        closes = [r.close for r in rows[j - 19 : j + 1]]
        avg = fmean(closes)
        dev = pstdev(closes)
        return (closes[-1] - avg) * d > 2 * dev, dev / avg

    # Completed intervals strictly before the signal. Confirm a 5m pivot only after
    # three full bars on its right. These are price levels, not trade prints.
    levels = []
    for n in (5, 15):
        end = i // n * n
        values = [
            (max(r.high for r in rows[j - n : j]), min(r.low for r in rows[j - n : j]))
            for j in range(max(n, end - 11 * n), end + 1, n)
        ]
        if n == 15:
            levels.extend(values[-4:])
        else:
            for k in range(3, len(values) - 3):
                window = values[k - 3 : k + 4]
                high, low = values[k]
                if high == max(v[0] for v in window):
                    levels.append((high, None))
                if low == min(v[1] for v in window):
                    levels.append((None, low))
    overhead = [
        d * (v - price) for pair in levels for v in pair if v is not None and d * (v - price) > 0
    ]
    space = bool(overhead) and min(overhead) >= 2 * risk
    anchor = b.low if d > 0 else b.high
    support = [
        v
        for pair in levels
        for v in pair
        if v is not None and d * (price - v) >= 0 and abs(v - anchor) <= 0.75 * atr
    ]
    near = len(set(support)) >= 2
    # Five-minute CCI(14); no prior-session indicator carried through the open.
    end = (i + 1) // 5 * 5
    cci = False
    if end >= 70:
        tp = []
        for j in range(end - 65, end + 1, 5):
            chunk = rows[j - 5 : j]
            tp.append(
                (max(v.high for v in chunk) + min(v.low for v in chunk) + chunk[-1].close) / 3
            )
        mid = fmean(tp)
        mad = fmean(abs(t - mid) for t in tp)
        cci = mad > 0 and d * (tp[-1] - mid) >= 1.5 * mad
    travel = sum(abs(rows[j].close - rows[j - 1].close) for j in range(i - 4, i + 1))
    return (
        i >= 60 and d * (rows[i - 1].close - rows[i - 60].open) > 0,
        aligned(15),
        aligned(5),
        span > 0
        and d * (price - b.open) >= 0.6 * span
        and (b.high - price if d > 0 else price - b.low) <= 0.25 * span,
        space,
        near,
        b.volume >= 1.25 * fmean(r.volume for r in rows[i - 20 : i]),
        i >= 24 and bands(i)[0] and bands(i)[1] > bands(i - 5)[1],
        cci,
        travel > 0 and d * (price - rows[i - 5].close) >= 0.5 * travel,
    )


def candidates(
    rows: Sequence[Bar], family: str, *, require_equity_cost: bool = True, latest: bool = False
) -> Iterator[Candidate]:
    """One validated session. Prefix execution and batched replay use the same rules."""
    if family not in FAMILIES:
        raise ValueError("Unknown FLOW family")
    first = set()
    if family == "first":
        if len(rows) <= 30:
            return
        hi = max(b.high for b in rows[:30])
        lo = min(b.low for b in rows[:30])
        for side, predicate in (("CALL", lambda x: x > hi), ("PUT", lambda x: x < lo)):
            index = next((k for k in range(30, len(rows)) if predicate(rows[k].close)), None)
            if index is not None:
                first.add((index, side))
    triggers = (
        _reclaims(rows)
        if family == "reclaim"
        else _signals(rows, "trend" if family == "first" else family, require_equity_cost=False)
    )
    for i, s in triggers:
        if latest and i != len(rows) - 1:
            continue
        if family == "first":
            if (i, s.direction) not in first:
                continue
            level = hi if s.direction == "CALL" else lo
            s = replace(s, reason=f"首次收在开盘 30 分钟区间外（边界 {level:.2f}）\n{s.reason}")
        if require_equity_cost and not equity_cost_ok(s.reference, abs(s.reference - s.stop)):
            continue
        yield Candidate(i, s, _features(rows, i, s))


def breakout_volume(rows: Sequence[Bar], index: int) -> float:
    """Trigger minute relative to the prior 20 complete minutes, excluding itself."""
    if index < 20:
        return 0.0
    baseline = fmean(b.volume for b in rows[index - 20 : index])
    return rows[index].volume / baseline if baseline > 0 else 0.0


def continuation_score(
    bars: Sequence[Bar], signal: Signal, minute: datetime, plan: Plan
) -> int | None:
    """Re-evaluate the original direction and invalidation against one completed RTH prefix."""
    if not bars or minute <= signal.ts or bars[-1].ts != minute:
        return None
    rows = _sessions(bars, complete=False).get(signal.ts.date())
    if not rows or len(rows) < 21 or rows[-1].ts != minute or rows[-1].volume <= 0:
        return None
    i = len(rows) - 1
    return Candidate(i, signal, _features(rows, i, signal)).score(plan.profile)


def detect_scored(
    bars: Sequence[Bar], plan: Plan = ACTIVE, *, require_equity_cost: bool = True
) -> tuple[Signal | None, int]:
    if not bars:
        return None, 0
    ts = bars[-1].ts
    ts = ts.astimezone(ET) if ts.tzinfo else ts.replace(tzinfo=ET)
    rows = _sessions(bars, complete=False).get(ts.date())
    if not rows or rows[-1].ts != ts:
        return None, 0
    item = next(
        candidates(rows, plan.family, latest=True, require_equity_cost=require_equity_cost), None
    )
    return (item.qualified(plan), item.score(plan.profile)) if item else (None, 0)


def detect_weighted(
    bars: Sequence[Bar], plan: Plan = ACTIVE, *, require_equity_cost: bool = True
) -> Signal | None:
    return detect_scored(bars, plan, require_equity_cost=require_equity_cost)[0]
