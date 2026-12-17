"""Closed-minute confirmation for live W1 breakouts. No option or account reads."""

from datetime import datetime, timedelta

from app.services.flow_strategy import Bar, Signal, _sessions
from app.services.flow_weighted import _atr

MINUTE = timedelta(minutes=1)
RULE = "retest_v1"
WINDOW = 5
DIRECT = 85
RECLAIM = 75
WAITING = ("waiting", "armed")


def start(
    book: dict,
    symbol: str,
    rows: list[Bar],
    signal: Signal,
    score: int,
    rvol: float,
    close: datetime,
) -> None:
    """Freeze the original boundary and trigger volume, never a rolling replacement."""
    at = signal.ts
    end = at.replace(hour=11, minute=30) if at.hour < 12 else at.replace(hour=15, minute=20)
    deadline = min(at + WINDOW * MINUTE, end, close - 6 * MINUTE)
    if deadline < at + (1 if score >= RECLAIM else 2) * MINUTE:
        return
    rows = _sessions(rows, complete=False)[at.date()]
    prior = rows[:30] if signal.strategy == "first" else rows[-21:-1]
    up = signal.direction == "CALL"
    level = max(b.high for b in prior) if up else min(b.low for b in prior)
    book.setdefault("retests", []).append(
        dict(
            symbol=symbol,
            ts=at.isoformat(),
            side=signal.direction,
            level=level,
            score=score,
            rvol=rvol,
            deadline=deadline.isoformat(),
            checked=at.isoformat(),
            status="waiting",
            volume=rows[-1].volume,
            atr=_atr(rows, len(rows) - 1),
            stop=signal.stop,
            target=signal.target,
            strategy=signal.strategy,
            max_minutes=signal.max_minutes,
        )
    )


def pending(book: dict, now: datetime, fresh: dict) -> dict[str, dict]:
    """One pending setup per symbol and book. Never buy on a missed confirmation."""
    minute = now.replace(second=0, microsecond=0)
    active = {}
    for item in book.get("retests", ()):
        if item["status"] not in WAITING:
            continue
        expected = datetime.fromisoformat(item["checked"]) + MINUTE
        missing = now.second >= 20 and item["symbol"] not in fresh
        if (
            book.get("finished")
            or minute > datetime.fromisoformat(item["deadline"])
            or minute > expected
            or (minute == expected and (now.second > 25 or missing))
        ):
            item["status"] = "expired"
        else:
            active[item["symbol"]] = item
    return active


def _rejection(b: Bar, prev: Bar, d: int, item: dict) -> bool:
    wick = min(b.open, b.close) - b.low if d > 0 else b.high - max(b.open, b.close)
    edge = b.low if d > 0 else b.high
    distance = d * (edge - item["level"])
    engulf = (
        d * (prev.close - prev.open) < 0
        and d * (b.open - prev.close) <= 0
        and d * (b.close - prev.open) >= 0
    )
    return (
        b.volume < item["volume"]
        and -0.5 * item["atr"] <= distance <= 0.1 * item["atr"]
        and b.high > b.low
        and (wick >= max(abs(b.close - b.open), 0.25 * (b.high - b.low)) or engulf)
    )


def check(item: dict, bars: list[Bar], minute: datetime) -> Signal | None:
    """Advance exactly one closed bar. A pivot is only tradable on a later close."""
    checked = datetime.fromisoformat(item["checked"])
    if item["status"] not in WAITING or minute <= checked:
        return None
    rows = _sessions(bars, complete=False).get(minute.date())
    if (
        minute != checked + MINUTE
        or minute > datetime.fromisoformat(item["deadline"])
        or not rows
        or len(rows) < 2
        or rows[-1].ts != minute
        or not rows[-1].volume
    ):
        item["status"] = "expired"
        return None
    prev, b = rows[-2:]
    item["checked"] = minute.isoformat()
    up = item["side"] == "CALL"
    d = 1 if up else -1
    lower, upper = sorted((item["stop"], item["target"]))
    if b.low <= lower or b.high >= upper:
        item["status"] = "invalid"
        return None
    level = item["level"]
    outside = d * (b.close - level)
    confirmed = False
    if outside <= 0:
        if outside < 0 and d * (prev.close - level) < 0:
            item["status"] = "failed"
            return None
        item["status"] = "waiting"
        item.pop("pivot", None)
    elif item["status"] == "armed":
        confirmed = d * (b.close - item["pivot"]) > 0
    elif _rejection(b, prev, d, item):
        item["retest_at"] = b.ts.isoformat()
        if item["score"] >= RECLAIM:
            confirmed = True
        else:
            item.update(status="armed", pivot=b.high if up else b.low)
    if not confirmed:
        if minute >= datetime.fromisoformat(item["deadline"]):
            item["status"] = "expired"
        return None

    # Only a subsequent valid book and a delivery receipt can promote this observation.
    item["status"] = "unpriced"
    label = "缩量回踩" if up else "缩量反抽"
    if "pivot" in item:
        label += "后二次突破" if up else "后二次跌破"
    return Signal(
        item["strategy"],
        b.ts,
        item["side"],
        b.close,
        item["stop"],
        item["target"],
        item["max_minutes"],
        f"{item['ts'][11:16]} 突破评分 {item['score']}/100 · 原边界 ${level}"
        f"\n{b.ts:%H:%M} {label}确认",
    )
