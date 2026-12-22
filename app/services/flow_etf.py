"""Multi-timeframe breakout alerts using the existing channel ledger. No orders."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from datetime import datetime, timedelta
from time import monotonic

from app.integrations.flow_quotes import PollQuotes
from app.services.flow import EQUITY_RULE, ETF_RULE, LIVE_ETFS, budget_trade, eligible
from app.services.flow_etf_quotes import follow_etf, pick_etf, reference, screen_etf
from app.services.flow_opening_rules import entry_context
from app.services.flow_plan import PremiumTargets
from app.services.flow_strategy import Bar, Signal, _sessions
from app.services.flow_universe import live_equities, valid_root
from app.services.flow_weighted import (
    MIN_BREAKOUT_VOLUME,
    TREND,
    Candidate,
    _atr,
    _features,
    breakout_volume,
)

log = logging.getLogger(__name__)
SYMBOLS = LIVE_ETFS
MINUTE = timedelta(minutes=1)
WARNING_TIMING = "warning_v2"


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
        "多周期突破观察",
    )


def warning(symbol: str, rows: list[Bar], close: datetime, *, equity: bool = False) -> dict | None:
    """Last bar of one validated RTH prefix. Never include the trigger bucket in its range."""
    # Historical replays use the universe recorded that day. Production passes
    # only names from this session's filtered list, never arbitrary input.
    if len(rows) < 22 or (symbol not in SYMBOLS and not (equity and valid_root(symbol))):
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


def confirmation(item: dict, rows: list[Bar]) -> Signal | None:
    """Only the scheduled close may confirm the frozen breakout level."""
    if not rows or rows[-1].ts != datetime.fromisoformat(item["due"]):
        return None
    d = 1 if item["side"] == "CALL" else -1
    if d * (rows[-1].close - item["level"]) <= 0 or _direction(rows)[0] != d:
        return None
    return _signal(rows, d)


async def _sample(item: dict, feed: PollQuotes, now: datetime) -> None:
    minute = now.replace(second=0, microsecond=0)
    samples = item.setdefault("samples", {})
    origin = item["ts"] if item.get("entry_timing") == WARNING_TIMING else item["due"]
    for delay in (5, 15):
        at = datetime.fromisoformat(origin) + delay * MINUTE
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


def _allowed(state: dict, symbol: str, side: str, minute: datetime) -> bool:
    # Preserve the day's limits across the switch. Shared Discord entries count once.
    history = {}
    for book in (state, state["trend"]):
        for i, trade in enumerate(book.get("trades", [])):
            if trade["symbol"] != symbol or (
                trade.get("opening_shadow") or trade.get("etf_shadow") or trade.get("missed_entry")
            ):
                continue
            receipt = book.get("receipts", {}).get(f"entry{i}")
            key = receipt if type(receipt) is int else (book is state, i)
            history[key] = trade
    ordered = sorted(history.values(), key=lambda t: t["entry_at"])
    return (
        eligible(ordered, minute)
        and all("exit_at" in trade and not trade.get("unpriced") for trade in ordered)
        and sum(t["signal"]["direction"] == side for t in ordered) < 2
    )


def reconcile_entries(state: dict) -> None:
    """Do not claim a channel alert was delivered until the tracker has a receipt."""
    trend = state["trend"]
    for item in state.get("etf_watch", {}).get("events", []):
        if item["status"] != "sending":
            continue
        index = item["entry_index"]
        receipt = trend.get("receipts", {}).get(f"entry{index}")
        if type(receipt) is int and receipt > 0:
            item["status"] = "official"
        elif state.get("finished") or trend["trades"][index].get("missed_entry"):
            item["status"] = "expired"


async def _resolve(item, rows, feed, targets, now, close, state, opening):
    bar = rows[-1]
    item.update(close=bar.close, resolved_at=bar.ts.isoformat())
    d = 1 if item["side"] == "CALL" else -1
    early = item.get("entry_timing") == WARNING_TIMING
    if early:
        # Only the warning just produced from this closed prefix can take this route.
        # Keep the original due time for the separate post-close comparison.
        if not item.get("live") or bar.ts != datetime.fromisoformat(item["ts"]):
            item["status"] = "expired"
            return
        signal = _signal(rows, d)
    else:
        signal = confirmation(item, rows)
    if signal is None:
        item["status"] = "failed"
        return
    symbol = item["symbol"]
    live = item.get("live", False)
    if live and not _allowed(state, symbol, item["side"], bar.ts):
        item["status"] = "blocked"
        return
    item["status"] = "unpriced"
    try:
        async with asyncio.timeout(3):
            if not live:
                option = await screen_etf(feed, targets, symbol, signal, now, close)
                if option:
                    item.update(status="confirmed", option=option)
                return
            quote = await pick_etf(feed, targets, symbol, signal, now, close)
        if quote is None:
            return
        warning_at = datetime.fromisoformat(item["ts"])
        direction = "上破" if d > 0 else "下破"
        timing = "1 分钟放量触发" if early else "3 分钟收盘确认"
        signal = replace(
            signal,
            reason=(
                f"{warning_at:%H:%M} 放量{direction} ${item['level']:,.2f} · {item['score']} 分\n"
                f"15 分钟偏向 · {item['bias15']} · 5 分钟方向延续 · {timing}"
            ),
        )
        context = entry_context(symbol, signal.direction, signal.ts, opening)
        trade = budget_trade(signal, quote, targets, rows, item["rvol"], context)
        trade.update(
            entry_rule=ETF_RULE if symbol in SYMBOLS else EQUITY_RULE,
            etf_trigger=item["ts"],
            breakout_level=item["level"],
            breakout_score=item["score"],
        )
        if early:
            trade["entry_timing"] = WARNING_TIMING
        trades = state["trend"]["trades"]
        item.update(status="sending", entry_index=len(trades), option=reference(quote, targets))
        trades.append(trade)
    except Exception as exc:
        if early:
            item["skip_reason"] = "timeout" if isinstance(exc, TimeoutError) else "screen_error"
        log.warning("event=flow_etf_screen_failed error_type=%s", type(exc).__name__)


async def _screen(item, rows, feed, targets, now, close, state, opening, screen_until):
    # Keep the old ETF confirmation path intact. All immediate entries and deferred
    # stock entries share a bounded screening window so later cards cannot go stale.
    if item["symbol"] in SYMBOLS and item.get("entry_timing") != WARNING_TIMING:
        await _resolve(item, rows, feed, targets, now, close, state, opening)
        return
    remaining = screen_until - monotonic()
    if remaining > 0:
        try:
            async with asyncio.timeout(remaining):
                await _resolve(item, rows, feed, targets, now, close, state, opening)
            return
        except TimeoutError:
            pass
    item.update(status="expired", resolved_at=rows[-1].ts.isoformat())


async def advance_etf(
    state: dict,
    bars: dict,
    feed: PollQuotes,
    targets: PremiumTargets,
    now: datetime,
    close: datetime,
    *,
    live: bool = False,
    early_entry: bool = False,
    opening: dict | None = None,
    started: float | None = None,
) -> None:
    """Screen a fresh warning immediately or finish a previously queued confirmation."""
    minute = now.replace(second=0, microsecond=0)
    # All stocks may confirm on the same boundary. Protect already-priced
    # entries from a queue of slow option chains sharing one OpenD connection.
    start = monotonic() if started is None else started
    screen_until = start + min(8, (minute + timedelta(seconds=26) - now).total_seconds())
    watch = state.setdefault("etf_watch", {})
    events = watch.setdefault("events", [])
    if live:
        ledger = state.get("trend") or {}
        if (
            ledger.get("delivery") != "channels"
            or "owner_id" in ledger
            or ledger.get("finished")
            or state.get("finished")
        ):
            return
        watch.setdefault("live_since", minute.isoformat())
        watch.setdefault("equity_since", minute.isoformat())
        if early_entry:
            watch.setdefault("warning_since", minute.isoformat())
    receipts = state.get("receipts", {})
    active = {
        t["symbol"]
        for ledger in (state, state.get("trend") or {})
        for t in ledger.get("trades", [])
        if not (
            t.get("reason")
            or t.get("opening_shadow")
            or t.get("etf_shadow")
            or t.get("missed_entry")
        )
    }
    # Legacy observation-only sessions remain ETF-only. The approved live scope
    # follows the same task-local universe as quote collection and the radar.
    symbols = (*SYMBOLS, *live_equities()) if live else SYMBOLS
    for symbol in symbols:
        history = [item for item in events if item["symbol"] == symbol]
        current = history[-1] if history else None
        rows = _sessions(bars.get(symbol, ()), complete=False).get(minute.date())
        fresh = rows and rows[-1].ts == minute and now.second < 26 and minute < close
        if current and current["status"] == "pending":
            due = datetime.fromisoformat(current["due"])
            if live and early_entry:
                # Switching the entry clock may retire old warnings, never backfill them.
                current.update(
                    status="expired", resolved_at=minute.isoformat(), skip_reason="timing_changed"
                )
            elif current.get("entry_timing") == WARNING_TIMING or bool(current.get("live")) != live:
                # Never promote a stale immediate entry or a previous observation.
                current.update(status="expired", resolved_at=minute.isoformat())
            elif symbol in active:
                current.update(
                    status="blocked" if live else "official", resolved_at=minute.isoformat()
                )
            elif minute > due or (minute == due and now.second >= 26):
                current.update(status="expired", resolved_at=minute.isoformat())
            elif minute == due and fresh:
                receipt = receipts.get(marker(current))
                if type(receipt) is int and receipt > 0:
                    await _screen(
                        current, rows, feed, targets, now, close, state, opening, screen_until
                    )
                else:
                    current.update(status="expired", resolved_at=minute.isoformat())
            continue
        relevant = [e for e in history if bool(e.get("live")) == live]
        if not fresh or symbol in active or len(relevant) >= 3:
            continue
        if relevant and minute < datetime.fromisoformat(relevant[-1]["ts"]) + 15 * MINUTE:
            continue
        if item := warning(symbol, rows, close, equity=symbol not in SYMBOLS):
            if live:
                if not _allowed(state, symbol, item["side"], minute):
                    continue
                item["live"] = True
            events.append(item)
            if live and early_entry:
                item["entry_timing"] = WARNING_TIMING
                await _screen(item, rows, feed, targets, now, close, state, opening, screen_until)
    if not live:
        await sample_delivered(state, feed, now)


async def sample_delivered(state: dict, feed: PollQuotes, now: datetime) -> None:
    """Observe the same option at +5/+15 even after the primary plan closes."""
    events = state.get("etf_watch", {}).get("events", [])
    receipts = state.get("receipts", {})
    for item in events:
        if item.get("live"):
            if item["status"] != "official" or not item.get("option"):
                continue
            receipt = state["trend"].get("receipts", {}).get(f"entry{item['entry_index']}")
        elif item["status"] == "confirmed":
            receipt = receipts.get(marker(item) + "_confirm")
        else:
            continue
        if type(receipt) is int and receipt > 0:
            await _sample(item, feed, now)
