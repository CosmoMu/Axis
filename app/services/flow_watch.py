"""Underlying-only price observations, separate from both signal ledgers and performance."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, time, timedelta
from statistics import fmean, median

from app.services.flow_strategy import Bar, _close, _sessions
from app.services.trading_calendar import ET

MINUTE = timedelta(minutes=1)
LIFETIME = 5
# Leave one full 8-second poll before the :26 cutoff, even if a ticker is halted.
PARTIAL_AT = 16
WINDOW_LIMITS = (5, 3, 4)
LIMIT = sum(WINDOW_LIMITS)
PER_TICKER = 2
PAUSE = 5
TICKER_PAUSE = 30
NAMES = {"OR5": "开盘 5 分钟", "OR15": "开盘 15 分钟", "R20": "滚动 20 分钟"}


@dataclass(frozen=True)
class WatchEvent:
    symbol: str
    index: int
    kind: str
    side: str
    level: float
    strength: int
    ts: datetime
    price: float
    vwap: float
    volume_ratio: float
    aligned_5: bool
    aligned_15: bool | None


def watch_end(ts: datetime) -> datetime | None:
    close = _close(ts.astimezone(ET).date())
    return min(close - 6 * MINUTE, close.replace(hour=15, minute=20)) if close else None


def watch_levels(rows: Sequence[Bar], i: int) -> tuple[str, float, float] | None:
    """Completed reference bars for index i, also usable before the next minute arrives."""
    if i < 5 or i > len(rows):
        return None
    if i < 15:
        kind, base = "OR5", rows[:5]
    elif i < 30:
        kind, base = "OR15", rows[:15]
    else:
        kind, base = "R20", rows[i - 20 : i]
    return kind, max(b.high for b in base), min(b.low for b in base)


def watch_candidates(
    symbol: str, rows: Sequence[Bar], *, latest: bool = False
) -> Iterator[WatchEvent]:
    """A validated 09:31-starting ET session. Do not reuse W1's late warmup for early bars."""
    if len(rows) < 6:
        return
    end = watch_end(rows[0].ts)
    if not end:
        return
    seen = set()
    volume = turnover = 0.0
    ranges = []
    vwaps = []
    for i, bar in enumerate(rows):
        if bar.ts > end:
            break
        prev = rows[i - 1].close if i else bar.open
        ranges.append(max(prev, bar.high) - min(prev, bar.low))
        volume += bar.volume
        turnover += (bar.high + bar.low + bar.close) / 3 * bar.volume
        vwaps.append(turnover / volume if volume else None)
        if i >= 30 and latest and i != len(rows) - 1:
            continue
        levels = watch_levels(rows, i)
        if not levels:
            continue
        kind, high, low = levels
        d = 1 if bar.close > high else -1 if bar.close < low else 0
        if not d:
            continue
        if kind != "R20":
            # Consume the first close on each side even if it fails the quality checks.
            if (kind, d) in seen:
                continue
            seen.add((kind, d))
        elif (d > 0 and prev > max(b.high for b in rows[i - 21 : i - 1])) or (
            d < 0 and prev < min(b.low for b in rows[i - 21 : i - 1])
        ):
            continue
        if latest and i != len(rows) - 1:
            continue
        level = high if d > 0 else low
        span = bar.high - bar.low
        atr = fmean(ranges[max(0, i - 14) : i])
        typical = median(b.volume for b in rows[max(0, i - 10) : i])
        vwap = vwaps[i]
        prev_vwap = vwaps[i - 3]
        if (
            not vwap
            or not prev_vwap
            or not typical
            or not bar.volume
            or atr <= 0
            or span <= 0
            or d * (bar.close - vwap) <= 0
            or d * (bar.close - level) < 0.1 * atr
            or d * (bar.close - bar.open) < 0.5 * span
            or (bar.high - bar.close if d > 0 else bar.close - bar.low) > 0.25 * span
        ):
            continue
        ratio = bar.volume / typical
        five_end = (i + 1) // 5 * 5
        fifteen_end = (i + 1) // 15 * 15
        aligned5 = d * (rows[five_end - 1].close - rows[five_end - 5].open) > 0
        aligned15 = (
            d * (rows[fifteen_end - 1].close - rows[fifteen_end - 15].open) > 0
            if fifteen_end
            else None
        )
        strength = (
            25 * (ratio >= 1.25)
            + 20 * (d * (vwap - prev_vwap) > 0)
            + 20 * aligned5
            + 15 * (d * (bar.close - level) >= 0.25 * atr)
            + 10 * (aligned15 is True)
            + 10 * (d * (bar.close - bar.open) >= 0.7 * span)
        )
        if strength < 70:
            continue
        yield WatchEvent(
            symbol,
            i,
            kind,
            "CALL" if d > 0 else "PUT",
            level,
            strength,
            bar.ts,
            bar.close,
            vwap,
            ratio,
            aligned5,
            aligned15,
        )


def window(ts: datetime) -> int:
    clock = ts.astimezone(ET).time().replace(second=0, microsecond=0)
    if clock <= time(11, 30):
        return 0
    return 1 if clock < time(13, 30) else 2


def choose(events: Sequence[WatchEvent], history: Sequence[WatchEvent]) -> list[WatchEvent]:
    """One observation at a time. Use the score, not ticker iteration order, to break ties."""
    if not events or len(history) >= LIMIT:
        return []
    minute = events[0].ts
    block = window(minute)
    if sum(window(h.ts) == block for h in history) >= WINDOW_LIMITS[block]:
        return []
    if any(minute - h.ts < PAUSE * MINUTE for h in history):
        return []
    for event in sorted(events, key=lambda e: (-e.strength, -e.volume_ratio, e.symbol)):
        prior = [h for h in history if h.symbol == event.symbol]
        if len(prior) >= PER_TICKER or any(minute - h.ts < TICKER_PAUSE * MINUTE for h in prior):
            continue
        return [event]
    return []


def unpack(item: dict) -> WatchEvent:
    values = item["event"]
    return WatchEvent(**{**values, "ts": datetime.fromisoformat(values["ts"]).astimezone(ET)})


def watch_marker(event: WatchEvent) -> str:
    return f"watch_{event.symbol}_{event.ts:%H%M}"


def watch_outcome(item: dict, event: WatchEvent) -> str:
    """Read only follow-up minute closes 4 and 5. The result cannot trigger orders."""
    if item.get("gap") or item.get("last") is None:
        return "数据不足"
    if item["slot"] < LIFETIME:
        return "待确认"
    if item.get("penultimate") is None:
        return "数据不足"
    direction = 1 if event.side == "CALL" else -1
    last = direction * (item["last"] - event.level)
    prior = direction * (item["penultimate"] - event.level)
    if last < 0:
        return "失效"
    if last > 0 and prior > 0:
        return "已确认"
    return "回落"


def observe_watch(
    state: dict, bars: dict[str, list[Bar]], now: datetime, symbols: Sequence[str]
) -> dict:
    """Compute an independent JSON snapshot. Never mutate trades, receipts or shadow results."""
    now = now.astimezone(ET)
    minute = now.replace(second=0, microsecond=0)
    previous = state.get("watch", {})
    items = [dict(item) for item in previous.get("events", [])]
    history = [unpack(item) for item in items]
    finished = bool(state.get("finished"))
    rows = {}
    if not finished:
        for symbol in symbols:
            session = _sessions(bars.get(symbol, []), complete=False).get(minute.date())
            if session and session[-1].ts <= minute:
                rows[symbol] = session

    # Only replay the original five closes, even if the bot returned hours later.
    for item, event in zip(items, history, strict=True):
        if event.symbol not in symbols or item["slot"] >= LIFETIME:
            continue
        elapsed = int((minute - event.ts) // MINUTE)
        if elapsed <= item["slot"] and not finished:
            continue
        series = rows.get(event.symbol, [])
        n = min(elapsed, LIFETIME)
        if len(series) > event.index + n and series[event.index].ts == event.ts:
            follow = series[event.index + 1 : event.index + n + 1]
            direction = 1 if event.side == "CALL" else -1
            item.update(
                slot=n,
                last=follow[-1].close,
                penultimate=follow[-2].close if n == LIFETIME else None,
                retest=any(direction * (bar.close - event.level) <= 0 for bar in follow),
            )
        elif finished or elapsed > LIFETIME or (elapsed == LIFETIME and now.second >= PARTIAL_AT):
            item.update(slot=LIFETIME, gap=True, last=None)

    result = {**previous, "events": items}
    if finished or now.second > 25 or previous.get("scanned", "") >= minute.isoformat():
        return result
    if now.second < PARTIAL_AT and sum(s[-1].ts == minute for s in rows.values()) < len(symbols):
        return result
    result["scanned"] = minute.isoformat()
    # A pending delivery also reserves the symbol until that entry is marked missed.
    # Keep editing an existing observation, but do not open a second one over a trade.
    trend = state.get("trend") or {}
    ledgers = [state]
    if "owner_id" not in trend and trend.get("delivery", "channels") == "channels":
        ledgers.append(trend)
    occupied = {
        trade["symbol"]
        for book in ledgers
        for trade in book.get("trades", [])
        if "reason" not in trade
        and "exit_at" not in trade
        and not trade.get("opening_shadow")
        and not trade.get("etf_shadow")
        and not trade.get("missed_entry")
    }
    # A graded breakout already has a dedicated observation and confirmation path.
    occupied.update(
        item["symbol"]
        for book in ledgers
        for item in book.get("retests", ())
        if item["status"] in ("waiting", "armed", "sending")
        or item["checked"] == minute.isoformat()
    )
    occupied.update(
        item["symbol"]
        for item in state.get("etf_watch", {}).get("events", ())
        if item.get("live")
        and (
            item["status"] in ("pending", "sending")
            or item.get("resolved_at") == minute.isoformat()
        )
    )
    candidates = [
        event
        for symbol, series in rows.items()
        if symbol not in occupied and series[-1].ts == minute
        for event in watch_candidates(symbol, series, latest=True)
    ]
    for event in choose(candidates, history):
        packed = {**asdict(event), "ts": event.ts.isoformat()}
        items.append(dict(event=packed, slot=0, last=event.price, retest=False))
    return result
