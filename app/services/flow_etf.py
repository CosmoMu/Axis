"""Private ETF observations. No trade ledger, account access or inferred option fills."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta

from app.integrations.flow_quotes import PollQuotes
from app.services.flow_etf_quotes import follow_etf, screen_etf
from app.services.flow_plan import PremiumTargets
from app.services.flow_strategy import Bar, Signal, _sessions
from app.services.flow_weighted import (
    MIN_BREAKOUT_VOLUME,
    TREND,
    Candidate,
    _atr,
    _features,
    breakout_volume,
)

log = logging.getLogger(__name__)
SYMBOLS = ("QQQ", "SPY")
MINUTE = timedelta(minutes=1)


def marker(item: dict) -> str:
    return f"etf_{item['symbol']}_{datetime.fromisoformat(item['ts']):%H%M}"


def _direction(rows: list[Bar]) -> tuple[int, float]:
    """VWAP and its slope at the last completed 5m boundary, plus current alignment."""
    end = len(rows) // 5 * 5
    if end < 10 or not rows[-1].volume:
        return 0, 0.0
    volume = turnover = 0.0
    vwap = {}
    for i, bar in enumerate(rows, 1):
        volume += bar.volume
        turnover += bar.volume * (bar.high + bar.low + bar.close) / 3
        if i in (end - 5, end, len(rows)):
            if not volume:
                return 0, 0.0
            vwap[i] = turnover / volume
    ref = vwap[end]
    d = 1 if rows[end - 1].close > ref else -1
    if (
        d * (rows[end - 1].close - ref) <= 0
        or d * (ref - vwap[end - 5]) <= 0
        or d * (rows[-1].close - vwap[len(rows)]) <= 0
    ):
        return 0, ref
    return d, ref


def _signal(rows: list[Bar], d: int) -> Signal | None:
    b = rows[-1]
    atr = _atr(rows, len(rows) - 1)
    swing = min(x.low for x in rows[-5:]) if d > 0 else max(x.high for x in rows[-5:])
    risk = max(2.5 * atr, abs(b.close - swing) + 0.2 * atr)
    if not 0 < risk <= 5 * atr:
        return None
    return Signal(
        "trend",
        b.ts,
        "CALL" if d > 0 else "PUT",
        b.close,
        b.close - d * risk,
        b.close + 1.5 * d * risk,
        TREND.hold,
        "ETF 突破观察",
    )


def warning(symbol: str, rows: list[Bar], close: datetime) -> dict | None:
    """Last bar of one validated RTH prefix. Never include the trigger bucket in its range."""
    if symbol not in SYMBOLS or len(rows) < 22:
        return None
    i = len(rows) - 1
    b = rows[i]
    minute = b.ts.hour * 60 + b.ts.minute
    due = b.ts + (3 - len(rows) % 3) * MINUTE
    if not (591 <= minute <= 690 or 810 <= minute <= 920) or due >= close - 5 * MINUTE:
        return None
    rvol = breakout_volume(rows, i)
    if rvol < MIN_BREAKOUT_VOLUME:
        return None
    d, vwap = _direction(rows)
    if not d:
        return None
    start = i // 3 * 3
    base = rows[start - 9 : start]
    level = max(x.high for x in base) if d > 0 else min(x.low for x in base)
    atr = _atr(rows, i)
    if atr <= 0 or d * (b.close - level) < 0.1 * atr or d * (b.close - b.open) < 0.2 * atr:
        return None
    signal = _signal(rows, d)
    if signal is None:
        return None
    candidate = Candidate(i, signal, _features(rows, i, signal))
    score = candidate.score(TREND.profile)
    if score < TREND.minimum:
        return None
    end = len(rows) // 15 * 15
    block = rows[end - 15 : end]
    net = block[-1].close - block[0].open
    return {
        "symbol": symbol,
        "side": signal.direction,
        "ts": b.ts.isoformat(),
        "due": due.isoformat(),
        "price": b.close,
        "level": level,
        "rvol": rvol,
        "score": score,
        "vwap": vwap,
        "bias15": "多" if net > 0 else "空" if net < 0 else "震荡",
        "high15": max(x.high for x in block),
        "low15": min(x.low for x in block),
        "status": "pending",
    }


async def _sample(item: dict, feed: PollQuotes, now: datetime) -> None:
    minute = now.replace(second=0, microsecond=0)
    samples = item.setdefault("samples", {})
    for delay in (5, 15):
        at = datetime.fromisoformat(item["due"]) + delay * MINUTE
        key = str(delay)
        if key in samples or minute < at:
            continue
        bid = None
        if minute == at:
            try:
                async with asyncio.timeout(2):
                    bid = await follow_etf(feed, item["option"], now)
            except Exception as exc:
                log.warning("event=flow_etf_sample_failed error_type=%s", type(exc).__name__)
        samples[key] = {
            "minute": at.isoformat(),
            "bid": bid,
            "change": bid / item["option"]["ask"] - 1 if bid is not None else None,
        }


async def _resolve(item, rows, feed, targets, now, close):
    bar = rows[-1]
    item.update(close=bar.close, resolved_at=bar.ts.isoformat())
    d = 1 if item["side"] == "CALL" else -1
    if d * (bar.close - item["level"]) <= 0 or _direction(rows)[0] != d:
        item["status"] = "failed"
        return
    signal = _signal(rows, d)
    item["status"] = "unpriced"
    if signal is None:
        return
    try:
        async with asyncio.timeout(3):
            option = await screen_etf(feed, targets, item["symbol"], signal, now, close)
    except Exception as exc:
        log.warning("event=flow_etf_screen_failed error_type=%s", type(exc).__name__)
        return
    if option:
        item.update(status="confirmed", option=option)


async def advance_etf(
    state: dict,
    bars: dict,
    feed: PollQuotes,
    targets: PremiumTargets,
    now: datetime,
    close: datetime,
) -> None:
    """Persist a bounded observation history, independently of both production plans."""
    minute = now.replace(second=0, microsecond=0)
    events = state.setdefault("etf_watch", {}).setdefault("events", [])
    receipts = state.get("receipts", {})
    active = {
        t["symbol"]
        for ledger in (state, state.get("trend") or {})
        for t in ledger.get("trades", [])
        if not (t.get("reason") or t.get("opening_shadow") or t.get("missed_entry"))
    }
    for symbol in SYMBOLS:
        history = [item for item in events if item["symbol"] == symbol]
        current = history[-1] if history else None
        rows = _sessions(bars.get(symbol, ()), complete=False).get(minute.date())
        fresh = rows and rows[-1].ts == minute and now.second < 26 and minute < close
        if current and current["status"] == "pending":
            due = datetime.fromisoformat(current["due"])
            if symbol in active:
                current.update(status="official", resolved_at=minute.isoformat())
            elif minute > due or (minute == due and now.second >= 26):
                current.update(status="expired", resolved_at=minute.isoformat())
            elif minute == due and fresh:
                if isinstance(receipts.get(marker(current)), int):
                    await _resolve(current, rows, feed, targets, now, close)
                else:
                    current.update(status="expired", resolved_at=minute.isoformat())
            continue
        if not fresh or symbol in active or len(history) >= 3:
            continue
        if current and minute < datetime.fromisoformat(current["ts"]) + 15 * MINUTE:
            continue
        if item := warning(symbol, rows, close):
            events.append(item)
    # Follow only an actually delivered confirmation, even if a later alert exists.
    for item in events:
        if item["status"] == "confirmed" and isinstance(
            receipts.get(marker(item) + "_confirm"), int
        ):
            await _sample(item, feed, now)
