"""Option quote alerts and offline simulation. No futures feed or broker orders."""

from __future__ import annotations

import logging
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
    contract_code,
    entry_codes,
    entry_spread_ok,
    selection_note,
    target_costs,
)
from app.services import flow_retest
from app.services.flow_opening_rules import END, ETFS, entry_context
from app.services.flow_plan import (
    CONTROLS,
    POLICIES,
    PRIMARY,
    PremiumTargets,
    premium_targets,
    start_plan,
    step_plan,
    try_drawdown_add,
)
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
from app.services.flow_universe import live_symbols
from app.services.flow_watch import PARTIAL_AT
from app.services.flow_weighted import (
    ACTIVE,
    MIN_BREAKOUT_VOLUME,
    TREND,
    Plan,
    breakout_volume,
    continuation_score,
    detect_scored,
)

logger = logging.getLogger(__name__)
RULE = "trend"
LIVE_ETFS = ("QQQ", "SPY")
ETF_RULE = "etf_531_v1"
EQUITY_RULE = "equity_531_v1"
MULTI_RULES = (ETF_RULE, EQUITY_RULE)
DYNAMIC_HOLD = "dynamic_v1"
MINUTE = timedelta(minutes=1)
PROXY_MINUTES = 15
ROUND_TRIP_FEE = 2.0
OPTION_MULTIPLIER = 100
EXIT_LABELS = {
    "TP": "标的触及目标",
    "SL": "标的触及失效位",
    "TIME": "达到跟踪时限",
    "HOLD_WEAK": "续持条件未满足",
    "HOLD_DATA": "续持检查缺少有效行情",
    "PREMIUM_SL": "期权买一触及 SL",
    "TRAIL_SL": "期权买一触及移动 SL",
    "REVERSAL": "连续两根分钟线收回突破位内",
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
    if quote.symbol not in ETF_FUTURES and not quotes_only:
        return None
    costs = target_costs(signal, quote)
    if costs is None:
        return None
    move, decay = costs
    spread = Decimal(str(quote.ask)) - Decimal(str(quote.bid))
    friction = spread
    if not quotes_only:
        friction += Decimal(str(ROUND_TRIP_FEE)) / OPTION_MULTIPLIER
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


def comparison_legs(trade: dict) -> dict[str, dict]:
    """Bad or partial research records must not interrupt the live alert."""
    saved = trade.get("comparisons")
    if not isinstance(saved, dict):
        return {}
    return {key: leg for key, leg in saved.items() if isinstance(leg, dict)}


def finish(state: dict) -> None:
    for book in (state, state.get("shadow_setups", {})):
        for item in book.get("retests", ()):
            if item["status"] in flow_retest.WAITING:
                item["status"] = "expired"
    for trade in state["trades"]:
        for leg in comparison_legs(trade).values():
            if _open(leg):
                leg.setdefault("reason", "CLOSE")
                leg["unpriced"] = True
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
    if budgeted:
        args = (symbol, signal.direction, signal.reference, day)
        allowed = entry_codes(*args, expiry=quote.expiry)
    else:
        allowed = (contract_code(symbol, signal.direction, signal.reference, day),)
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


def needs_quotes(trade: dict) -> bool:
    """An alternative can outlive the public trade without keeping the public card open."""
    if trade.get("proxy"):
        return False
    if _open(trade) and ("reason" in trade or ("plan" in trade and not trade.get("missed_entry"))):
        return True
    return not trade.get("missed_entry") and any(
        _open(leg) for leg in comparison_legs(trade).values()
    )


def _open(leg: dict) -> bool:
    return "exit_at" not in leg and not leg.get("unpriced")


def _start_comparisons(trade: dict, targets: PremiumTargets, series: list[Bar]) -> None:
    prior = series[-21:-1]
    direction = trade["signal"]["direction"]
    controls = {}
    for key in CONTROLS:
        if POLICIES[key].reversal and len(prior) != 20:
            continue
        controls[key] = {"plan": start_plan(trade["entry"], targets=targets, policy=key)}
    if len(prior) == 20:
        trade["breakout_level"] = (
            max(b.high for b in prior) if direction == "CALL" else min(b.low for b in prior)
        )
    if trade.get("hold_rule") == DYNAMIC_HOLD:
        # Same contract, size, risk and timestamps; only the hold/runner rule differs.
        controls[PRIMARY] = {"plan": start_plan(trade["entry"], targets=targets, policy=PRIMARY)}
    trade["comparisons"] = controls


def _dynamic_trigger(
    trade: dict,
    signal: Signal,
    recent: list[Bar],
    minute: datetime,
    close: datetime,
    poll_second: int,
) -> tuple[str, datetime] | None:
    """Replay closed bars only. A missed conditional checkpoint cannot be priced later."""
    cutoff = close - 2 * MINUTE
    plan = trade["plan"]
    runner_at = next(
        (datetime.fromisoformat(e["at"]) for e in plan["events"] if e["action"] in ("TP1", "TP2")),
        None,
    )
    review = signal.ts + signal.max_minutes * MINUTE
    if trade.get("hold_checked"):
        review = datetime.fromisoformat(trade["hold_checked"]) + MINUTE
    missed = not plan["stage"] and review < minute and review < cutoff
    last = review if missed else min(minute, cutoff)
    edge = trade.get("breakout_level", signal.reference)
    direction = 1 if signal.direction == "CALL" else -1
    previous = None
    for bar in recent:
        if bar.ts <= signal.ts:
            continue
        if bar.ts > last:
            break
        runner = runner_at is not None and bar.ts > runner_at
        result = exit_check(signal, bar)
        if result and (result[1] == "SL" or (result[1] == "TP" and not runner)):
            return result[1], bar.ts
        if runner and direction * (bar.close - edge) < 0:
            if previous == bar.ts - MINUTE:
                return "REVERSAL", bar.ts
            previous = bar.ts
    if missed:
        return "HOLD_DATA", review
    if minute >= cutoff:
        return "CLOSE", cutoff
    if (
        not plan["stage"]
        and minute == review
        and poll_second >= PARTIAL_AT
        and (not recent or recent[-1].ts != minute)
    ):
        return "HOLD_DATA", minute
    return None


def _review_hold(trade: dict, quote: OptionQuote, recent: list[Bar]) -> str | None:
    """One decision per completed minute; intraminute SL and TP stay quote-driven."""
    minute = quote.timestamp.replace(second=0, microsecond=0)
    signal = restore_signal(trade)
    plan = trade["plan"]
    if (
        plan["stage"]
        or minute < signal.ts + signal.max_minutes * MINUTE
        or trade.get("hold_checked") == minute.isoformat()
    ):
        return None
    if not recent or recent[-1].ts != minute:
        # Allow late minute bars on the next poll, without deferring a price stop.
        return None
    direction = 1 if signal.direction == "CALL" else -1
    edge = trade.get("breakout_level", signal.reference)
    units = Decimal(100 * (plan["qty"] + plan["added_qty"]))
    failures = []
    if Decimal(str(quote.bid)) * units <= Decimal(str(plan["spent"])):
        failures.append("买一未高于持仓均价")
    if direction * (recent[-1].close - edge) <= 0:
        failures.append("收盘未守住突破位")
    if failures:
        trade["hold_note"] = "，".join(failures)
        return "HOLD_WEAK"
    # The first extension arms the same 15% trailing protection even below +10%.
    trail = float(Decimal(str(plan["peak"])) * Decimal("0.85"))
    stop = max(plan["sl"], trail)
    plan.update(can_add=False, trail_active=True, sl=stop, trail_sl=stop)
    if quote.bid <= stop:
        return "TRAIL_SL"
    trade.setdefault("extended_at", quote.timestamp.isoformat())
    trade["hold_checked"] = minute.isoformat()
    return None


def _due(
    leg: dict,
    signal: Signal,
    recent: list[Bar],
    minute: datetime,
    close: datetime,
    strict: bool,
    edge: float | None,
    *,
    poll_second: int = 0,
) -> bool:
    """Latch each exit before requesting the book. Never price a missed minute later."""
    if "reason" not in leg and leg.get("hold_rule") == DYNAMIC_HOLD:
        if result := _dynamic_trigger(leg, signal, recent, minute, close, poll_second):
            leg.update(reason=result[0], trigger=result[1].isoformat())
    elif "reason" not in leg:
        previous = None
        for bar in recent:
            if bar.ts <= signal.ts:
                continue
            result = exit_check(signal, bar)
            if result:
                leg.update(reason=result[1], trigger=bar.ts.isoformat())
                break
            if edge is not None:
                failed = bar.close < edge if signal.direction == "CALL" else bar.close > edge
                if failed and previous == bar.ts - MINUTE:
                    leg.update(reason="REVERSAL", trigger=bar.ts.isoformat())
                    break
                previous = bar.ts if failed else None
        if "reason" not in leg and minute >= _signal_deadline(signal, close):
            trigger = _signal_deadline(signal, close) if strict else minute
            leg.update(
                reason="CLOSE" if minute >= close - 2 * MINUTE else "TIME",
                trigger=trigger.isoformat(),
            )
    if "reason" in leg and strict and minute != datetime.fromisoformat(leg["trigger"]):
        leg["unpriced"] = True
        return False
    return True


def _observe(
    leg: dict,
    trade: dict,
    quote: OptionQuote,
    confirmed: bool,
    quotes_only: bool,
    *,
    recent: list[Bar] | None = None,
) -> None:
    if "reason" not in leg:
        if quote.timestamp <= datetime.fromisoformat(trade["entry_at"]):
            return
        dynamic = leg.get("hold_rule") == DYNAMIC_HOLD
        reason = step_plan(leg["plan"], quote, confirmed=confirmed, keep_runner=dynamic)
        if dynamic and not reason:
            reason = _review_hold(leg, quote, recent or [])
        if not reason:
            return
        leg.update(reason=reason, trigger=quote.timestamp.isoformat())
    if quote.timestamp >= datetime.fromisoformat(leg["trigger"]):
        leg.update(exit_at=quote.timestamp.isoformat(), exit=quote.bid)
        if quotes_only:
            leg["exit_ask"] = quote.ask
        else:
            leg["net"] = round((quote.bid - trade["entry"]) * OPTION_MULTIPLIER - ROUND_TRIP_FEE, 2)


def _review_drawdown(
    leg: dict,
    trade: dict,
    quote: OptionQuote,
    signal: Signal,
    recent: list[Bar],
    plan: Plan,
    close: datetime,
) -> bool:
    """One decision at the original 30% stop. Never wait for a future recovery bar."""
    if "reason" in leg or "decision" in leg:
        return False
    p = leg["plan"]
    if (
        p.get("policy") != "score30"
        or p["added"]
        or p["stage"]
        or quote.bid > p["initial_sl"]
        or quote.timestamp <= datetime.fromisoformat(p["last_at"] or trade["entry_at"])
    ):
        return False
    minute = quote.timestamp.replace(second=0, microsecond=0)
    score = continuation_score(recent, signal, minute, plan)
    direction = 1 if signal.direction == "CALL" else -1
    if score is None or "breakout_level" not in trade:
        reason = "NO_SCORE"
    elif score < plan.minimum:
        reason = "WEAK_SCORE"
    elif direction * (recent[-1].close - trade["breakout_level"]) <= 0:
        reason = "LOST_BREAKOUT"
    elif quote.timestamp >= _signal_deadline(signal, close) - 3 * MINUTE:
        reason = "TOO_LATE"
    elif not try_drawdown_add(p, quote):
        reason = "RISK_OR_BOOK"
    else:
        reason = "CONFIRMED"
    added = reason == "CONFIRMED"
    leg["decision"] = dict(
        at=quote.timestamp.isoformat(),
        score=score,
        action="ADD" if added else "EXIT",
        reason=reason,
        bid=quote.bid,
        ask=quote.ask,
    )
    return added


def _comparison_failed(leg: dict, exc: Exception) -> None:
    leg.update(unpriced=True, reason="COMPARISON_FAILED")
    logger.warning("event=flow_comparison_failed error_type=%s", type(exc).__name__)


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
    targets: PremiumTargets | None = None,
    opening: dict | None = None,
    shadow_first: bool = False,
    defer_multi: bool = False,
) -> None:
    """In quote-only mode both plans require fresh option books and record no fills or P&L."""
    if state.get("finished"):
        return
    minute = now.replace(second=0, microsecond=0)
    trend = plan == TREND
    if budgeted and (not quotes_only or not isinstance(feed, PollQuotes)):
        raise ValueError("Budget plans require shared, quote-only data")
    strict_book = trend or quotes_only
    if budgeted and targets is None:
        targets = premium_targets()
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
    symbols = live_symbols() if budgeted else SYMBOLS
    fresh = {s: b for s, b in bars.items() if s in symbols and b and b[-1].ts == minute}
    journal = feed.journal if budgeted and weighted else None
    if journal:
        journal.bars(now, fresh)
    state["coverage"] = sorted(fresh)
    # Poll each contract once for all eligible variants. A completed public outcome
    # never gets overwritten by an alternative's later quote or exit.
    pending = []
    for trade in trades:
        if trade.get("proxy"):
            if _open(trade):
                _advance_proxy(trade, fresh.get(trade["symbol"], []), now, close)
            continue
        if not _open(trade) and not needs_quotes(trade):
            continue
        signal = restore_signal(trade)
        recent = fresh.get(trade["symbol"], [])
        active = []
        if (
            _open(trade)
            and _due(
                trade, signal, recent, minute, close, strict_book, None, poll_second=now.second
            )
            and (
                "reason" in trade
                or (budgeted and trade.get("plan") and not trade.get("missed_entry"))
            )
        ):
            active.append(trade)
        if budgeted and not trade.get("missed_entry"):
            for key, leg in comparison_legs(trade).items():
                if not _open(leg):
                    continue
                try:
                    edge = trade["breakout_level"] if POLICIES[key].reversal else None
                    if _due(leg, signal, recent, minute, close, True, edge):
                        active.append(leg)
                except Exception as exc:
                    _comparison_failed(leg, exc)
        if active:
            pending.append((trade, signal, recent, active))
    if pending:
        quotes = await feed.quotes(list(dict.fromkeys(t["code"] for t, *_ in pending)), now)
        for trade, signal, recent, active in pending:
            quote = quotes.get(trade["code"])
            if not quote or (
                strict_book
                and (
                    quote.code != trade["code"]
                    or not _book_ok(
                        quote,
                        trade["symbol"],
                        signal,
                        now,
                        close,
                        exiting=True,
                        budgeted="plan" in trade,
                    )
                )
            ):
                continue
            if journal:
                journal.held(now, plan, signal, recent, quote)
            direction = 1 if signal.direction == "CALL" else -1
            confirmed = bool(
                recent
                and recent[-1].ts > signal.ts
                and now < _signal_deadline(signal, close) - 3 * MINUTE
                and direction * (recent[-1].close - signal.reference)
                >= 0.25 * abs(signal.reference - signal.stop)
            )
            for leg in active:
                if leg is trade:
                    _observe(leg, trade, quote, confirmed, quotes_only, recent=recent)
                else:
                    try:
                        if _review_drawdown(leg, trade, quote, signal, recent, plan, close):
                            continue
                        _observe(leg, trade, quote, confirmed, True)
                    except Exception as exc:
                        _comparison_failed(leg, exc)
    if defer_multi:
        # Continue managing every existing plan, but a pre-cutover retest must
        # never become either a live entry or a retrospective shadow trade.
        for setup in state.get("retests", ()):
            if setup["status"] in flow_retest.WAITING:
                setup["status"] = "expired"
        return
    await scan_entries(
        state,
        fresh,
        feed,
        now,
        close,
        weighted=weighted,
        plan=plan,
        quotes_only=quotes_only,
        budgeted=budgeted,
        targets=targets,
        opening=opening,
        shadow_first=shadow_first,
    )


async def scan_entries(
    state,
    fresh,
    feed,
    now,
    close,
    *,
    weighted=True,
    plan=ACTIVE,
    quotes_only=True,
    budgeted=True,
    targets=None,
    opening=None,
    shadow_first=False,
    etf_shadow=False,
) -> None:
    """Run legacy candidates once. Hidden controls run only after channel alerts."""
    minute = now.replace(second=0, microsecond=0)
    # Keep old stock scoring and retests in a separate, non-published namespace.
    # etf_shadow remains the persisted exclusion flag for both asset classes.
    setups = state.setdefault("shadow_setups", {}) if etf_shadow else state
    pending = flow_retest.pending(setups, now, fresh) if weighted and budgeted else {}
    if state.get("finished") or minute >= close - 5 * MINUTE or now.second > 25:
        return
    trend = plan == TREND
    strict_book = trend or quotes_only
    trades = state["trades"]
    seen = setups.setdefault("seen", {})
    journal = feed.journal if budgeted and weighted else None
    for symbol, series in fresh.items():
        if budgeted and symbol not in live_symbols():
            continue
        if not series or series[-1].ts != minute:
            continue
        if seen.get(symbol) == minute.isoformat():
            continue
        seen[symbol] = minute.isoformat()
        shadow = shadow_first and not trend and symbol in ETFS and minute.time() <= END
        graded = weighted and budgeted and not shadow and symbol not in LIVE_ETFS
        watch = pending.get(symbol) if graded else None
        history = [
            t
            for t in trades
            if t["symbol"] == symbol
            and bool(t.get("etf_shadow")) == etf_shadow
            and bool(t.get("opening_shadow")) == shadow
        ]
        if not eligible(history, minute):
            if watch:
                watch["status"] = "unpriced"
            continue
        # A hypothetical share commission cannot rule out a directional alert.
        # Preserve the original eligibility check before opening any option.
        apply_cost = trend or symbol not in ETF_FUTURES
        if watch:
            signal = flow_retest.check(watch, series, minute)
            score = watch["score"]
        elif weighted:
            signal, score = detect_scored(series, plan, require_equity_cost=apply_cost)
        else:
            signal = detect(series, RULE, require_equity_cost=apply_cost)
        if signal is None:
            continue
        if weighted and sum(t["signal"]["direction"] == signal.direction for t in history) >= 2:
            continue
        if etf_shadow:
            skip_log = state.setdefault("etf_shadow_skips", {})
        else:
            skip_log = state.setdefault("opening_shadow_skips", {}) if shadow else state
        if budgeted:
            rvol = watch["rvol"] if watch else breakout_volume(series, len(series) - 1)
            if rvol < MIN_BREAKOUT_VOLUME:
                if journal:
                    journal.candidate(
                        now, plan, symbol, signal, rvol, targets, fresh, skip="VOLUME"
                    )
                _skip(skip_log, "突破成交量不足前 20 分钟均量的 1.25 倍")
                continue
            if targets.entry_limit < targets.entry:
                if journal:
                    journal.candidate(now, plan, symbol, signal, rvol, targets, fresh, skip="CAP")
                _skip(skip_log, "可用额度低于首笔门槛")
                continue
            if graded and not watch and score < flow_retest.DIRECT:
                flow_retest.start(setups, symbol, series, signal, score, rvol, close)
                continue
            if (
                watch
                and apply_cost
                and not equity_cost_ok(signal.reference, abs(signal.reference - signal.stop))
            ):
                _skip(skip_log, "回踩确认后可用空间不足")
                continue
            context = entry_context(symbol, signal.direction, signal.ts, opening)
            observed = [] if journal else None
            quote = await feed.select_budget(
                symbol,
                signal.direction,
                signal.reference,
                now,
                budget=float(targets.entry_limit),
                minimum=float(targets.entry),
                signal=signal,
                total_target=float(targets.total),
                quality=True,
                observed=observed,
            )
            if journal:
                journal.candidate(
                    now,
                    plan,
                    symbol,
                    signal,
                    rvol,
                    targets,
                    fresh,
                    observed,
                    quote,
                    opening=context,
                    breakout=watch,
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
            _skip(skip_log, "无符合预算与行情要求的合约" if budgeted else "报价缺失或失效")
            continue
        rejected = option_hurdle(signal, quote, quotes_only=quotes_only)
        if rejected and strict_book:
            # A failed option screen must never be reported as a futures trade.
            _skip(skip_log, rejected)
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
            _skip(skip_log, "价差过宽" if rejected else "成本过高")
            continue
        if budgeted:
            try:
                trade = budget_trade(
                    signal,
                    quote,
                    targets,
                    series,
                    rvol,
                    context,
                    dynamic=not (shadow or etf_shadow),
                )
            except ValueError:
                _skip(skip_log, "无符合预算与行情要求的合约")
                continue
            if shadow:
                trade["opening_shadow"] = True
            if etf_shadow:
                trade["etf_shadow"] = True
            if watch:
                trade.update(
                    entry_rule=flow_retest.RULE,
                    breakout_level=watch["level"],
                    breakout_at=watch["ts"],
                    breakout_score=score,
                    retest_at=watch["retest_at"],
                )
                watch.update(status="shadow" if etf_shadow else "sending", entry_index=len(trades))
        else:
            trade = _entry(signal, quote)
            if quotes_only:
                trade["entry_bid"] = quote.bid
        trades.append(trade)


def _entry(signal: Signal, quote: OptionQuote) -> dict:
    return dict(
        symbol=quote.symbol,
        signal=signal_data(signal),
        code=quote.code,
        contract=f"{quote.symbol} {quote.expiry:%m/%d} {quote.strike:g}{quote.side[0]}",
        entry=quote.ask,
        entry_at=quote.timestamp.isoformat(),
    )


def budget_trade(
    signal: Signal,
    quote: OptionQuote,
    targets: PremiumTargets,
    series: list[Bar],
    rvol: float,
    context: dict | None,
    *,
    dynamic: bool = True,
) -> dict:
    """A screened option book starts the same risk plan for all production strategies."""
    trade = _entry(signal, quote)
    trade.update(
        entry_bid=quote.bid,
        plan=start_plan(quote.ask, targets=targets, policy=PRIMARY),
        entry_rule="volume_cost_v1",
        rvol=rvol,
        selection_note=f"突破量 {rvol:.2f} 倍 · {selection_note(quote)}",
    )
    if context:
        trade["opening"] = context
    if dynamic:
        trade["hold_rule"] = DYNAMIC_HOLD
    try:
        _start_comparisons(trade, targets, series)
    except Exception as exc:
        logger.warning("event=flow_controls_unavailable error_type=%s", type(exc).__name__)
    return trade
