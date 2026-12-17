"""Silent stock/ETF comparisons on the primary feed's completed minute bars.

One JSON ledger per session. Only existing positions may catch up after a
restart. A new signal must be observed in its own minute.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta

from app.services.flow_strategy import (
    COOLDOWN_MINUTES,
    MAX_LOSSES,
    MAX_TRADES,
    NOTIONAL,
    Bar,
    Signal,
    _cost,
    _sessions,
    exit_check,
)
from app.services.flow_universe import live_symbols
from app.services.flow_weighted import ACTIVE, FAMILIES, candidates
from app.services.trading_calendar import ET

MINUTE = timedelta(minutes=1)
PLANS = (
    ACTIVE,
    replace(ACTIVE, profile="equal"),
    *(replace(ACTIVE, family=f) for f in FAMILIES if f != ACTIVE.family),
)


def _local(ts: datetime) -> datetime:
    return ts.astimezone(ET) if ts.tzinfo else ts.replace(tzinfo=ET)


def _advance(trade: dict, rows: list[Bar]) -> None:
    signal = Signal(
        trade["family"],
        datetime.fromisoformat(trade["ts"]),
        trade["side"],
        trade["reference"],
        trade["stop"],
        trade["target"],
        trade["hold"],
        "",
    )
    # _sessions validated a continuous prefix from 09:31. Never reconsider
    # an already processed minute if a subsequent snapshot revises it.
    last = datetime.fromisoformat(trade.get("checked", trade["ts"]))
    start = (last - rows[0].ts) // MINUTE + 1
    for bar in rows[start:]:
        trade["checked"] = bar.ts.isoformat()
        if trade["status"] == "pending":
            entry = bar.open
            qty = int(NOTIONAL / entry)
            if not qty or (entry - signal.stop) * (entry - signal.target) >= 0:
                trade.update(status="skipped", reason="SIZE" if not qty else "GAP")
                return
            # Bar timestamps mark the end. The next minute opens at signal.ts.
            trade.update(status="open", entry=entry, entry_at=trade["ts"], shares=qty)
        result = exit_check(signal, bar)
        if result:
            price, reason = result
            entry, qty = trade["entry"], trade["shares"]
            sign = 1 if signal.direction == "CALL" else -1
            net = sign * (price - entry) * qty - _cost(qty, entry, price)
            trade.update(
                status="closed",
                exit=price,
                exit_at=bar.ts.isoformat(),
                reason=reason,
                net=net,
                stress=net - qty * (entry + price) * 0.0001,
            )
            return


def _eligible(history: list[dict], minute: datetime) -> bool:
    return (
        len(history) < MAX_TRADES
        and sum(t["net"] < 0 for t in history) < MAX_LOSSES
        and (
            not history
            or minute >= datetime.fromisoformat(history[-1]["exit_at"]) + COOLDOWN_MINUTES * MINUTE
        )
    )


def _possible(rows: list[Bar]) -> set[str]:
    """Cheap necessary conditions only. The shared detector makes every decision."""
    b = rows[-1]
    minute = b.ts.hour * 60 + b.ts.minute
    if len(rows) < 21 or not b.volume or not (591 <= minute <= 690 or 810 <= minute <= 920):
        return set()
    families = set()
    if len(rows) > 60:
        families.add("reclaim")
    if b.open == b.close:
        return families
    families.add("vwap")
    prior = rows[-21:-1]
    high, low = max(r.high for r in prior), min(r.low for r in prior)
    if b.low < low or b.high > high:
        families.add("sweep")
    if b.close > high or b.close < low:
        families.add("trend")
        if len(rows) > 30 and (
            b.close > max(r.high for r in rows[:30]) or b.close < min(r.low for r in rows[:30])
        ):
            families.add("first")
    if b.close > max(r.high for r in rows[:15]) or b.close < min(r.low for r in rows[:15]):
        families.add("orb")
    return families


def _observe_symbol(shadow: dict, symbol: str, rows: list[Bar], allow_signal: bool) -> None:
    minute = rows[-1].ts
    histories = {p.key: [] for p in PLANS}
    for trade in shadow["trades"]:
        if trade["symbol"] != symbol:
            continue
        if trade["status"] in ("pending", "open"):
            _advance(trade, rows)
        if trade["status"] != "skipped" and trade["plan"] in histories:
            histories[trade["plan"]].append(trade)
    if not allow_signal:
        return
    possible = _possible(rows)
    latest = {}
    for plan in PLANS:
        if plan.family not in possible:
            continue
        history = histories[plan.key]
        if history and history[-1]["status"] != "closed":
            continue
        if not _eligible(history, minute):
            continue
        if plan.family not in latest:
            latest[plan.family] = next(candidates(rows, plan.family, latest=True), None)
        item = latest[plan.family]
        if not item or item.score(plan.profile) < plan.minimum:
            continue
        signal = item.signal
        if sum(t["side"] == signal.direction for t in history) >= 2:
            continue
        shadow["trades"].append(
            dict(
                plan=plan.key,
                family=plan.family,
                symbol=symbol,
                ts=minute.isoformat(),
                side=signal.direction,
                score=item.score(plan.profile),
                reference=signal.reference,
                stop=signal.stop,
                target=signal.target,
                hold=plan.hold,
                status="pending",
            )
        )


def observe(state: dict, bars: dict[str, list[Bar]], now: datetime, close: datetime) -> None:
    """Update only state['shadow']. Missing/invalid prefixes may be retried."""
    now, close = _local(now), _local(close)
    minute = now.replace(second=0, microsecond=0)
    if now.date() != close.date() or now > close or state.get("finished"):
        return
    shadow = state.setdefault(
        "shadow",
        dict(
            date=now.date().isoformat(),
            plans=[p.key for p in PLANS],
            seen={},
            minutes={},
            trades=[],
            finished=False,
        ),
    )
    if shadow["finished"] or shadow["date"] != now.date().isoformat():
        return
    symbols = live_symbols()
    for symbol, series in bars.items():
        if symbol not in symbols or not series or _local(series[-1].ts) != minute:
            continue
        seen = shadow["seen"].get(symbol)
        if seen and datetime.fromisoformat(seen) >= minute:
            continue
        rows = _sessions(series, complete=False).get(minute.date())
        if not rows or rows[-1].ts != minute:
            continue
        _observe_symbol(shadow, symbol, rows, minute < close - 5 * MINUTE and now.second <= 25)
        shadow["seen"][symbol] = minute.isoformat()
        shadow["minutes"][symbol] = shadow["minutes"].get(symbol, 0) + 1


def settle_shadow(state: dict) -> None:
    """End the session without inventing a fill, exit, or zero P&L."""
    shadow = state.get("shadow")
    if not shadow or shadow["finished"]:
        return
    for trade in shadow["trades"]:
        if trade["status"] in ("pending", "open"):
            trade.update(status="missing", reason="NO_EXIT" if "entry" in trade else "NO_ENTRY")
    shadow["finished"] = True
