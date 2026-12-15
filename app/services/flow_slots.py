"""Offline FLOW comparisons with a single cash balance per variant."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from itertools import groupby
from math import isfinite
from statistics import StatisticsError, correlation
from typing import TYPE_CHECKING

from app.integrations.flow_quotes import commission, entry_rank
from app.services.flow_journal import SHADOW_PREMIUM_LIMIT
from app.services.flow_strategy import COOLDOWN_MINUTES, MAX_LOSSES, MAX_TRADES
from app.services.flow_weighted import ACTIVE, TREND

if TYPE_CHECKING:
    from app.services.flow_portfolio import Ticket

VARIANTS = ("single", "dual", "dual_score80", "dual_corr")
START_EQUITY = 1000
POSITION_CAP = SHADOW_PREMIUM_LIMIT
PORTFOLIO_CAP = 500
MIN_SCORE = 65
SECOND_SCORE = 80
CORR_WINDOW = 30
MIN_RETURNS = 20
CORR_LIMIT = 0.70
_MINUTE = timedelta(minutes=1)


def entry_size(ticket: Ticket, room=PORTFOLIO_CAP, cash=START_EQUITY) -> int:
    """Largest whole size within open premium, settled cash and observed depth."""
    unit = Decimal(str(ticket.price)) * 100
    if not unit.is_finite() or unit < 50:
        return 0
    cash = Decimal(str(cash))
    limit = min(Decimal(POSITION_CAP), Decimal(str(room)), cash)
    if limit < unit:
        return 0
    qty = int(limit // unit)
    if ticket.book is not None:
        for size in (ticket.book.bid_size, ticket.book.ask_size):
            if size is not None:
                qty = min(qty, size)
    while qty > 0 and qty * unit + commission(qty) > cash:
        qty -= 1
    return max(0, qty)


def _minute_return(ticket: Ticket, end: datetime) -> float | None:
    previous = ticket.bars.get(end - _MINUTE)
    current = ticket.bars.get(end)
    if (
        previous is None
        or current is None
        or previous.ts != end - _MINUTE
        or current.ts != end
        or not 0 < previous.close < float("inf")
        or not 0 < current.close < float("inf")
    ):
        return None
    return current.close / previous.close - 1


def _exposure(held: Ticket, incoming: Ticket, at: datetime) -> tuple[float | None, int]:
    """Signed Pearson correlation of paired minute returns through the signal close."""
    left, right = [], []
    first_close = at.replace(hour=9, minute=31)
    for i in range(CORR_WINDOW):
        end = at - i * _MINUTE
        if end - _MINUTE < first_close:
            break
        x, y = _minute_return(held, end), _minute_return(incoming, end)
        if x is not None and y is not None:
            left.append(x)
            right.append(y)
    n = len(left)
    if n < MIN_RETURNS:
        return None, n
    try:
        value = correlation(left, right)
    except StatisticsError:  # A constant series has no defined correlation.
        return None, n
    if not isfinite(value):
        return None, n
    if held.signal.direction != incoming.signal.direction:
        value = -value
    return round(value, 12), n


@dataclass
class _Entry:
    ticket: Ticket
    quantity: int
    premium: Decimal
    score: float
    coverage: float
    correlation: float | None
    samples: int


@dataclass
class _Position:
    entry: _Entry
    end: datetime
    row: dict


def _choose(tickets, at, profile, variant, held, cash):
    threshold = SECOND_SCORE if held and variant == "dual_score80" else MIN_SCORE
    room = PORTFOLIO_CAP - held.premium if held else PORTFOLIO_CAP
    shortlist = {}
    for t in tickets:
        if (
            t.signal.ts != at
            or t.signal.strategy not in (ACTIVE.family, TREND.family)
            or t.signal.direction not in ("CALL", "PUT")
        ):
            continue
        score, coverage = t.score(profile)
        if not isfinite(score) or score < threshold:
            continue
        qty = entry_size(t, room, cash)
        if not qty:
            continue
        premium = Decimal(str(t.price)) * 100 * qty
        rank = t.rank
        if t.book is not None:
            book = t.book
            if (
                book.code != t.code
                or book.symbol != t.symbol
                or book.side != t.signal.direction
                or not at <= book.timestamp <= (book.received_at or book.timestamp) < at + _MINUTE
            ):
                continue
            rank = entry_rank(
                t.signal.reference,
                book.strike,
                t.price,
                premium,
                Decimal(POSITION_CAP),
                book=book,
                signal=t.signal,
            )
            if rank is None:
                continue
        corr, samples = _exposure(held.ticket, t, at) if held else (None, 0)
        if held and variant == "dual_corr" and (corr is None or corr >= CORR_LIMIT):
            continue
        key = (-score, -coverage, -t.rvol, rank, t.symbol, t.code, t.signal.strategy)
        if t.symbol not in shortlist or key < shortlist[t.symbol][0]:
            shortlist[t.symbol] = key, _Entry(t, qty, premium, score, coverage, corr, samples)
    if not shortlist:
        return None, 0
    return min(shortlist.values(), key=lambda pair: pair[0])[1], len(shortlist)


def _session(batches, variant, ranking, equity, reserve, strict, delay):
    from app.services.flow_portfolio import simulate

    rows = []
    limit = 1 if variant == "single" else 2
    cash = equity - reserve
    count = streak = 0
    realized = Decimal(0)
    halted = False
    losses = Counter()
    sides = Counter()
    cool = {}
    opened: dict[str, _Position] = {}

    def settle(before):
        nonlocal halted, realized, streak, equity, reserve
        ordered = sorted(opened.values(), key=lambda p: (p.end, p.entry.ticket.symbol))
        for end, group in groupby(ordered, key=lambda p: p.end):
            # Same-minute outcomes are still unknown at the decision boundary.
            if before is not None and end >= before:
                break
            priced = []
            for pos in group:
                symbol = pos.entry.ticket.symbol
                del opened[symbol]
                row = pos.row
                rows.append(row)
                if "net" not in row:
                    reserve += pos.entry.premium + commission(pos.entry.quantity)
                    halted = True
                    continue
                priced.append(row)
                net = Decimal(str(row["net"]))
                equity += net
                realized += net
                losses[symbol] += int(net < 0)
                cool[symbol] = end + COOLDOWN_MINUTES * _MINUTE
            # Simultaneous exits provide a single observation of the balance.
            for row in priced:
                row["priced_balance"] = float(equity)
            streak = streak + len(priced) if all(r["net"] < 0 for r in priced) else 0
            if streak >= MAX_LOSSES or realized <= -50:
                halted = True

    for at, batch in sorted(batches.items()):
        settle(at)
        if halted or count >= MAX_TRADES:
            break
        while len(opened) < limit and count < MAX_TRADES:
            eligible = (
                t
                for t in batch
                if t.symbol not in opened
                and losses[t.symbol] < MAX_LOSSES
                and sides[t.symbol, t.signal.direction] < 2
                and at >= cool.get(t.symbol, at)
            )
            # At most one other symbol can be open when a slot is available.
            held = next(iter(opened.values())).entry if opened else None
            entry, competing = _choose(eligible, at, ranking, variant, held, cash)
            if entry is None:
                break
            t = entry.ticket
            row = simulate(t, strict=strict, cash=cash, delay=delay, quantity=entry.quantity)
            # Keep the entire initial premium committed until the final close.
            # Sales (including partial exits) never replenish today's buying power.
            cash -= entry.premium + commission(entry.quantity)
            count += 1
            sides[t.symbol, t.signal.direction] += 1
            row.update(
                variant=variant,
                profile=ranking,
                score=round(entry.score, 2),
                coverage=entry.coverage,
                family=t.signal.strategy,
                competing=competing,
                slot=len(opened) + 1,
                other=held.ticket.symbol if held else "",
                combined=float(entry.premium + (held.premium if held else 0)),
                cash_left=float(cash),
                correlation=entry.correlation,
                corr_samples=entry.samples,
                **t.components,
            )
            end = datetime.fromisoformat(row.get("exit_at") or row["missing_at"])
            opened[t.symbol] = _Position(entry, end, row)
    settle(None)
    return equity, reserve, rows


def slots_account(pool, variant, profile="composite", *, strict=True, delay=0):
    """Apply the same causal entry and settlement clock to all four research variants."""
    if variant not in VARIANTS:
        raise ValueError(f"Unknown FLOW account variant: {variant}")
    equity = Decimal(START_EQUITY)
    reserve = Decimal(0)
    rows = []
    for day in sorted(pool):
        ranking = profile[day] if isinstance(profile, Mapping) else profile
        equity, reserve, closed = _session(
            pool[day], variant, ranking, equity, reserve, strict, delay
        )
        rows.extend(closed)
    return rows
