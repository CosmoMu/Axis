"""Option quote alerts and offline simulation. No futures feed or broker orders."""

from __future__ import annotations

import math
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from app.integrations.flow_quotes import (
    ETF_FUTURES,
    MAX_ENTRY_SPREAD,
    MAX_SNAPSHOT_AGE,
    SYMBOLS,
    FlowQuotes,
    OptionQuote,
    PollQuotes,
    _parse_contract,
    budget_codes,
    contract_code,
    entry_spread_ok,
)
from app.services.flow_plan import ENTRY_MINIMUM, start_plan, step_plan
from app.services.flow_strategy import (
    COOLDOWN_MINUTES,
    MAX_LOSSES,
    MAX_TRADES,
    Bar,
    Signal,
    _close,
    detect,
    equity_cost_ok,
    exit_check,
)
from app.services.flow_weighted import ACTIVE, TREND, Plan, detect_weighted

RULE = "trend"
MINUTE = timedelta(minutes=1)
PROXY_MINUTES = 15
ROUND_TRIP_FEE = 2.0
OPTION_MULTIPLIER = 100
EXIT_LABELS = {
    "TP": "标的触及目标",
    "SL": "标的触及失效位",
    "TIME": "达到跟踪时限",
    "PREMIUM_SL": "期权买一触及 SL",
    "TP_FINAL": "期权买一触及最终止盈位",
    "CLOSE": "收盘前退出",
    "GAP": "ETF 数据中断",
}


def signal_data(signal: Signal) -> dict[str, Any]:
    return {**asdict(signal), "ts": signal.ts.isoformat()}


def restore_signal(trade: dict) -> Signal:
    raw = trade["signal"]
    return Signal(**{**raw, "ts": datetime.fromisoformat(raw["ts"])})


def _loss_status(item: dict) -> bool | None:
    """Use the observed ask-to-bid change, preserving historical simulation results."""
    if item.get("proxy"):
        return item.get("reason") == "SL"
    if item.get("net") is not None:
        return item["net"] < 0
    entry, exit_bid = item.get("entry"), item.get("exit")
    if item.get("unpriced") or not all(
        isinstance(value, (int, float)) and 0 < value < math.inf for value in (entry, exit_bid)
    ):
        return None
    return exit_bid < entry


def eligible(history: list[dict], minute: datetime) -> bool:
    return (
        len(history) < MAX_TRADES
        and sum(_loss_status(t) is True for t in history) < MAX_LOSSES
        and (
            not history
            or (
                "exit_at" in history[-1]
                and _loss_status(history[-1]) is not None
                and minute
                >= datetime.fromisoformat(history[-1]["exit_at"]) + COOLDOWN_MINUTES * MINUTE
            )
        )
    )


def option_hurdle(signal: Signal, quote: OptionQuote, *, quotes_only: bool = False) -> str | None:
    """Explain a rejected, otherwise valid book. Missing Greeks never imply high decay."""
    if not entry_spread_ok(quote):
        return f"期权买卖价差超过中间价的 {MAX_ENTRY_SPREAD:.0%}"
    if quote.symbol not in ETF_FUTURES:
        return None
    delta, theta = quote.delta, quote.theta
    direction = 1 if signal.direction == "CALL" else -1
    if (
        delta is None
        or not 0 < direction * delta <= 1
        or theta is None
        or not math.isfinite(theta)
        or theta > 0
    ):
        return None
    # First-order scenario at the target, in premium per share. Theta is per
    # calendar day. Never use this estimate as a fill or as realized P&L.
    # Decimal inputs preserve exact ties at both thresholds, including the spread.
    distance = Decimal(str(signal.target)) - Decimal(str(signal.reference))
    move = abs(Decimal(str(delta)) * distance)
    spread = Decimal(str(quote.ask)) - Decimal(str(quote.bid))
    friction = spread
    if not quotes_only:
        friction += Decimal(str(ROUND_TRIP_FEE)) / OPTION_MULTIPLIER
    decay = -Decimal(str(theta)) * min(PROXY_MINUTES, signal.max_minutes) / (24 * 60)
    if move <= friction:
        return "期权目标涨幅估算不足以覆盖价差" + ("" if quotes_only else "和手续费")
    if move <= friction + decay:
        return "计入估算时间损耗后，期权目标涨幅不足以覆盖交易成本"
    return None


def _signal_deadline(signal: Signal, close: datetime) -> datetime:
    return min(signal.ts + signal.max_minutes * MINUTE, close - 2 * MINUTE)


def _advance_proxy(trade: dict, bars: list[Bar], now: datetime, close: datetime) -> None:
    """Only ETF bars can resolve an alert. Replay a contiguous prefix after a restart."""
    signal = restore_signal(trade)
    deadline = _signal_deadline(signal, close)
    expected = signal.ts + MINUTE
    for bar in bars:
        if bar.ts <= signal.ts:
            continue
        if bar.ts != expected or bar.ts > deadline:
            break
        result = exit_check(signal, bar)
        if result or bar.ts == deadline:
            reason = result[1] if result else "CLOSE"
            trade.update(reason=reason, exit_at=bar.ts.isoformat())
            return
        expected += MINUTE
    # FlowCog retries missing series during the first 20 seconds of a minute.
    # Keep the ETF deadline fixed, but let a delayed final bar arrive on retry.
    if now >= deadline and (bars or now >= deadline + timedelta(seconds=20)):
        trade.update(reason="GAP", exit_at=deadline.isoformat())


def finish(state: dict) -> None:
    for trade in state["trades"]:
        if "exit_at" not in trade:
            if trade.get("proxy"):
                signal = restore_signal(trade)
                end = signal.ts + signal.max_minutes * MINUTE
                close = _close(signal.ts.date())
                if close:
                    end = _signal_deadline(signal, close)
                trade.update(reason="GAP", exit_at=end.isoformat())
                continue
            trade.setdefault("reason", "CLOSE")
            trade["unpriced"] = True
    state["finished"] = True


def _skip(state: dict, reason: str) -> None:
    state["skipped"] = state.get("skipped", 0) + 1
    reasons = state.setdefault("skip_reasons", {})
    reasons[reason] = reasons.get(reason, 0) + 1


def _book_ok(
    quote: OptionQuote,
    symbol: str,
    signal: Signal,
    now: datetime,
    close: datetime,
    *,
    exiting: bool = False,
    budgeted: bool = False,
) -> bool:
    """Validate the original contract and the quote received inside this decision window."""
    day = signal.ts.date()
    allowed = (
        budget_codes(symbol, signal.direction, signal.reference, day)
        if budgeted
        else (contract_code(symbol, signal.direction, signal.reference, day),)
    )
    if (
        quote.code not in allowed
        or _parse_contract(quote.code, day)
        != (quote.symbol, quote.expiry, quote.strike, quote.side)
        or not 0 < quote.bid <= quote.ask < math.inf
    ):
        return False
    # A request can finish after the poll started. Check both the OpenD receipt
    # and the current poll so a cached book never remains valid indefinitely.
    received = quote.received_at or now
    stamp = quote.timestamp
    minute = now.replace(second=0, microsecond=0)
    deadline = minute + (MINUTE if exiting else timedelta(seconds=26))
    return (
        stamp.tzinfo is not None
        and received.tzinfo is not None
        and now.date() == day
        and minute <= stamp <= received < min(deadline, close)
        and max(received, now) - stamp <= MAX_SNAPSHOT_AGE
    )


async def advance(
    state: dict,
    bars: dict[str, list[Bar]],
    feed: FlowQuotes | PollQuotes,
    now: datetime,
    close: datetime,
    *,
    weighted: bool = False,
    plan: Plan = ACTIVE,
    quotes_only: bool = False,
    budgeted: bool = False,
    premium_cap: float | None = None,
) -> None:
    """In quote-only mode both plans require fresh option books and record no fills or P&L."""
    if state.get("finished"):
        return
    minute = now.replace(second=0, microsecond=0)
    trend = plan == TREND
    if budgeted and (not quotes_only or not isinstance(feed, PollQuotes)):
        raise ValueError("Budget plans require shared, quote-only data")
    strict_book = trend or quotes_only
    if plan != ACTIVE and not (weighted and trend):
        raise ValueError("Unsupported option simulation plan")
    if weighted:
        if state.get("rule", plan.key) != plan.key:
            raise ValueError("Cannot mix option simulation plans")
        state["rule"] = plan.key
    trades = state.setdefault("trades", [])
    if now >= close:
        finish(state)
        return
    fresh = {s: b for s, b in bars.items() if s in SYMBOLS and b and b[-1].ts == minute}
    seen = state.setdefault("seen", {})
    state["coverage"] = sorted(fresh)
    # Latch the first exit even if a later bar recovers or the option quote is missing.
    pending = []
    for trade in trades:
        if "exit_at" in trade or trade.get("unpriced"):
            continue
        if trade.get("proxy"):
            _advance_proxy(trade, fresh.get(trade["symbol"], []), now, close)
            continue
        signal = restore_signal(trade)
        if "reason" not in trade:
            for bar in fresh.get(trade["symbol"], []):
                if bar.ts <= signal.ts:
                    continue
                result = exit_check(signal, bar)
                if result:
                    trade.update(reason=result[1], trigger=bar.ts.isoformat())
                    break
            if "reason" not in trade and (
                minute >= close - 2 * MINUTE or minute >= signal.ts + signal.max_minutes * MINUTE
            ):
                trade.update(
                    reason="CLOSE" if minute >= close - 2 * MINUTE else "TIME",
                    trigger=(
                        _signal_deadline(signal, close) if strict_book else minute
                    ).isoformat(),
                )
        if "reason" in trade:
            # Recovered bars may identify an old exit. A later book cannot price
            # that historical decision, even when the current snapshot is fresh.
            if strict_book and minute != datetime.fromisoformat(trade["trigger"]):
                trade["unpriced"] = True
                continue
            pending.append(trade)
        elif budgeted and trade.get("plan") and not trade.get("missed_entry"):
            pending.append(trade)
    if pending:
        quotes = await feed.quotes([t["code"] for t in pending], now)
        for trade in pending:
            quote = quotes.get(trade["code"])
            if (
                strict_book
                and quote
                and (
                    quote.code != trade["code"]
                    or not _book_ok(
                        quote,
                        trade["symbol"],
                        restore_signal(trade),
                        now,
                        close,
                        exiting=True,
                        budgeted="plan" in trade,
                    )
                )
            ):
                continue
            if not quote:
                continue
            if "reason" not in trade:
                if quote.timestamp <= datetime.fromisoformat(trade["entry_at"]):
                    continue
                signal = restore_signal(trade)
                recent = fresh.get(trade["symbol"])
                # Adds need a later closed bar in the breakout direction, not just a wider spread.
                direction = 1 if signal.direction == "CALL" else -1
                confirmed = bool(
                    recent
                    and recent[-1].ts > signal.ts
                    and now < _signal_deadline(signal, close) - 3 * MINUTE
                    and direction * (recent[-1].close - signal.reference)
                    >= 0.25 * abs(signal.reference - signal.stop)
                )
                reason = step_plan(trade["plan"], quote, confirmed=confirmed)
                if not reason:
                    continue
                trade.update(reason=reason, trigger=quote.timestamp.isoformat())
            if quote.timestamp >= datetime.fromisoformat(trade["trigger"]):
                trade.update(exit_at=quote.timestamp.isoformat(), exit=quote.bid)
                if quotes_only:
                    trade["exit_ask"] = quote.ask
                else:
                    trade["net"] = round(
                        (quote.bid - trade["entry"]) * OPTION_MULTIPLIER - ROUND_TRIP_FEE, 2
                    )
    if minute >= close - 5 * MINUTE or now.second > 25:
        return
    for symbol, series in fresh.items():
        if seen.get(symbol) == minute.isoformat():
            continue
        seen[symbol] = minute.isoformat()
        history = [t for t in trades if t["symbol"] == symbol]
        if not eligible(history, minute):
            continue
        # A hypothetical share commission cannot rule out a directional alert.
        # Preserve the original eligibility check before opening any option.
        apply_cost = trend or symbol not in ETF_FUTURES
        signal = (
            detect_weighted(series, plan, require_equity_cost=apply_cost)
            if weighted
            else detect(series, RULE, require_equity_cost=apply_cost)
        )
        if signal is None:
            continue
        if weighted and sum(t["signal"]["direction"] == signal.direction for t in history) >= 2:
            continue
        if budgeted:
            if premium_cap is not None and premium_cap < ENTRY_MINIMUM:
                _skip(state, "可用额度低于首笔门槛")
                continue
            quote = await feed.select_budget(
                symbol,
                signal.direction,
                signal.reference,
                now,
                budget=premium_cap,
                minimum=ENTRY_MINIMUM,
            )
        else:
            quote = await feed.select(symbol, signal.direction, signal.reference, now)
        if (
            not quote
            or (strict_book and not _book_ok(quote, symbol, signal, now, close, budgeted=budgeted))
            or quote.symbol != symbol
            or quote.side != signal.direction
            or not 0 < quote.bid <= quote.ask < math.inf
            or not minute <= quote.timestamp < minute + timedelta(seconds=26)
        ):
            _skip(state, "无符合预算与行情要求的合约" if budgeted else "报价缺失或失效")
            continue
        rejected = option_hurdle(signal, quote, quotes_only=quotes_only)
        if rejected and strict_book:
            # A failed option screen must never be reported as a futures trade.
            _skip(state, rejected)
            continue
        if rejected and symbol in ETF_FUTURES:
            trades.append(
                dict(
                    symbol=symbol,
                    proxy=True,
                    signal=signal_data(
                        replace(signal, max_minutes=min(PROXY_MINUTES, signal.max_minutes))
                    ),
                    entry_at=quote.timestamp.isoformat(),
                    route_reason=rejected,
                )
            )
            continue
        if rejected or (
            symbol in ETF_FUTURES
            and not equity_cost_ok(signal.reference, abs(signal.reference - signal.stop))
        ):
            _skip(state, "价差过宽" if rejected else "成本过高")
            continue
        trade = dict(
            symbol=symbol,
            signal=signal_data(signal),
            code=quote.code,
            contract=f"{symbol} {quote.expiry:%m/%d} {quote.strike:g}{quote.side[0]}",
            entry=quote.ask,
            entry_at=quote.timestamp.isoformat(),
        )
        if quotes_only:
            trade["entry_bid"] = quote.bid
        if budgeted:
            try:
                trade["plan"] = start_plan(quote.ask, budget=premium_cap, minimum=ENTRY_MINIMUM)
            except ValueError:
                _skip(state, "无符合预算与行情要求的合约")
                continue
        trades.append(trade)
