"""Read-only option references for confirmed multi-timeframe breakouts."""

from __future__ import annotations

import math
from datetime import datetime

from app.integrations.flow_quotes import (
    MAX_SNAPSHOT_AGE,
    OptionQuote,
    PollQuotes,
    _parse_contract,
    entry_rank,
    target_costs,
)
from app.services.flow import MINUTE, _book_ok, option_hurdle
from app.services.flow_plan import PremiumTargets, start_plan
from app.services.flow_strategy import Signal
from app.services.flow_universe import ACTIVE_ETFS, live_symbols


async def pick_etf(
    feed: PollQuotes,
    targets: PremiumTargets,
    symbol: str,
    signal: Signal,
    now: datetime,
    close: datetime,
) -> OptionQuote | None:
    """Select a fresh, sized book at confirmation. Never project a stock fill."""
    minute = now.replace(second=0, microsecond=0)
    if (
        symbol not in live_symbols()
        or signal.direction not in {"CALL", "PUT"}
        or not minute <= signal.ts <= now < close
        or not 0 < signal.reference < math.inf
        or not 0 < signal.target < math.inf
        or (signal.target - signal.reference) * (1 if signal.direction == "CALL" else -1) <= 0
        or signal.max_minutes <= 0
    ):
        return None

    observed: list[OptionQuote] = []
    await feed.select_budget(
        symbol,
        signal.direction,
        signal.reference,
        now,
        budget=float(targets.entry_limit),
        minimum=float(targets.entry),
        total_target=float(targets.total),
        signal=signal,
        quality=True,
        observed=observed,
    )
    pick = rank_snapshot(observed, targets, symbol, signal, now, close)
    if feed.journal:
        feed.journal.multi(now, symbol, signal, observed, pick)
    return pick


def rank_snapshot(
    observed: list[OptionQuote],
    targets: PremiumTargets,
    symbol: str,
    signal: Signal,
    now: datetime,
    close: datetime,
) -> OptionQuote | None:
    """Share one strict option screen between the bot and the timestamped replay."""
    if now.replace(second=0, microsecond=0) != signal.ts or now.second >= 26 or now >= close:
        return None
    # The general ranking tolerates missing Greeks and size. Re-rank the same
    # snapshot so an incomplete top pick cannot mask a complete second choice.
    ranked: list[tuple[float, OptionQuote]] = []
    for book in observed:
        if (
            book.received_at is None
            or not book.bid_size
            or not book.ask_size
            or not _book_ok(book, symbol, signal, now, close, budgeted=True)
            or target_costs(signal, book) is None
            or option_hurdle(signal, book, quotes_only=True)
        ):
            continue
        score = entry_rank(
            signal.reference,
            book.strike,
            book.ask,
            targets.entry,
            targets.entry_limit,
            book=book,
            signal=signal,
            total=targets.total,
        )
        if score is not None:
            ranked.append((score, book))
    return min(ranked, key=lambda pair: pair[0])[1] if ranked else None


async def screen_etf(feed, targets, symbol, signal, now, close) -> dict | None:
    if symbol not in ACTIVE_ETFS:
        return None
    pick = await pick_etf(feed, targets, symbol, signal, now, close)
    if pick is None:
        return None
    return reference(pick, targets)


def reference(pick: OptionQuote, targets: PremiumTargets) -> dict:
    symbol = pick.symbol
    return {
        "contract": f"{symbol} {pick.expiry:%m/%d} {pick.strike:g}{pick.side[0]}",
        "code": pick.code,
        "bid": pick.bid,
        "ask": pick.ask,
        "qty": start_plan(pick.ask, targets=targets)["qty"],
        "timestamp": pick.timestamp.isoformat(),
        "received_at": pick.received_at.isoformat(),
    }


async def follow_etf(feed: PollQuotes, option: dict, now: datetime) -> float | None:
    """Observe the original contract's fresh bid, never a replacement or stale mark."""
    code = option.get("code")
    contract = _parse_contract(code, now.date()) if isinstance(code, str) else None
    if not contract or contract[0] not in live_symbols():
        return None
    book = (await feed.quotes([code], now)).get(code)
    minute = now.replace(second=0, microsecond=0)
    if (
        book is None
        or book.code != code
        or (book.symbol, book.expiry, book.strike, book.side) != contract
        or not 0 < book.bid <= book.ask < math.inf
        or not book.bid_size
        or book.bid_size < option.get("qty", 1)
        or book.received_at is None
        or book.received_at.tzinfo is None
        or book.timestamp.tzinfo is None
        or not minute <= book.timestamp <= book.received_at < minute + MINUTE
        or max(now, book.received_at) - book.timestamp > MAX_SNAPSHOT_AGE
    ):
        return None
    return float(book.bid)
