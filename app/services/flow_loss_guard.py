"""Rebuild the owner-only LIVE risk latch from verified broker fills, never card P/L."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, time
from decimal import ROUND_CEILING, Decimal

from sqlalchemy import and_, or_, select

from app.db.models import PersonalFill, PersonalOrder
from app.integrations.flow_quotes import commission
from app.services.trading_calendar import ET

_LIMIT = "FLOW_DAILY_LOSS_LIMIT"
_UNVERIFIED = "FLOW_DAILY_LOSS_UNVERIFIED"
_ACTIONS = ("FLOW_ENTRY", "FLOW_ADD", "FLOW_TP1", "FLOW_TP2", "FLOW_EXIT")


@dataclass(frozen=True, slots=True)
class DailyLossGuard:
    blocked: bool
    streak: int
    reason: str | None
    closed: int


def _utc(stamp: datetime) -> datetime:
    # SQLite round-trips UTC columns without timezone information.
    return stamp.astimezone(UTC) if stamp.tzinfo else stamp.replace(tzinfo=UTC)


class _Unverified(Exception):
    pass


def _settle(orders, now: datetime) -> tuple[datetime, bool] | None:
    """A chain is one round trip. Charge each executed order once, even if split."""
    legs = {}
    contracts = set()
    for order, fills in orders.values():
        n = order.filled_quantity
        if not n and not fills and order.status not in {"FILLED", "PARTIALLY_FILLED"}:
            if order.average_fill_price not in (None, 0):
                raise _Unverified
            continue
        if (
            not order.contract_key
            or not order.broker_contract_code
            or not order.broker_order_id
            or order.purpose not in _ACTIONS
            or order.purpose in legs
            or order.side != ("BUY" if order.purpose in _ACTIONS[:2] else "SELL")
            or not 0 < n <= order.quantity
            or not (
                (order.status == "FILLED" and n == order.quantity)
                or (order.status in {"CANCELLED", "PARTIALLY_FILLED"} and n < order.quantity)
            )
            or not order.limit_price.is_finite()
            or order.limit_price <= 0
            or sum(f.quantity for f in fills) != n
        ):
            raise _Unverified
        total = Decimal(0)
        timestamps = []
        start = _utc(order.created_at).replace(microsecond=0)
        checked = min(now, _utc(order.last_broker_sync_at)) if order.last_broker_sync_at else now
        for fill in fills:
            price = fill.fill_price
            stamp = _utc(fill.executed_at)
            # The order stores the chain hash, the fill stores the actual broker code.
            if (
                not fill.broker_fill_id
                or fill.execution_source != "AXIS"
                or fill.contract_key != order.broker_contract_code
                or fill.side != order.side
                or fill.quantity <= 0
                or not price.is_finite()
                or price <= 0
                or (price > order.limit_price if order.side == "BUY" else price < order.limit_price)
                or not start <= stamp <= checked
            ):
                raise _Unverified
            total += price * fill.quantity
            timestamps.append(stamp)
        avg = order.average_fill_price
        if avg is None or not avg.is_finite() or abs(avg - total / n) > Decimal("0.0005"):
            raise _Unverified
        contracts.add(order.broker_contract_code)
        legs[order.purpose] = (min(timestamps), max(timestamps), n, total * 100)

    if not legs:
        return None
    if len(contracts) != 1 or "FLOW_ENTRY" not in legs:
        raise _Unverified
    balance = 0
    net = Decimal(0)
    last = None
    for action in _ACTIONS:
        if action not in legs:
            continue
        first, end, n, value = legs[action]
        if last is not None and (first < last or balance <= 0):
            raise _Unverified
        last = end
        # PersonalFill stores gross proceeds only. Mirror commission_breakdown's
        # per-order estimate and per-sale SEC rounding; do not trust realized_pnl.
        net -= commission(n)
        if action in _ACTIONS[:2]:
            balance += n
            net -= value
        else:
            balance -= n
            net += value - (value * Decimal("0.0000206")).quantize(
                Decimal("0.01"), rounding=ROUND_CEILING
            )
    if balance < 0:
        raise _Unverified
    return None if balance else (last, net < 0)


async def daily_loss_guard(session, svc, account_ref, now: datetime) -> DailyLossGuard:
    """Check before increasing risk under the existing settings lock. Never gate exits."""
    if not account_ref or not now.tzinfo:
        return DailyLossGuard(True, 0, _UNVERIFIED, 0)
    start = datetime.combine(now.astimezone(ET).date(), time.min, ET).astimezone(UTC)
    now = now.astimezone(UTC)
    scope = (
        PersonalOrder.guild_id == svc.guild_id,
        PersonalOrder.account_ref == account_ref,
        PersonalOrder.execution_mode == "LIVE",
        PersonalOrder.broker_environment == "REAL",
        PersonalOrder.axis_owned.is_(True),
        PersonalOrder.purpose.startswith("FLOW_", autoescape=True),
    )
    linked = and_(
        PersonalFill.personal_order_id == PersonalOrder.id,
        PersonalFill.guild_id == svc.guild_id,
        PersonalFill.account_ref == account_ref,
    )
    # Select today's affected chains, then load their complete history in the
    # same statement. An inner join would silently drop a missing execution.
    touched = (
        select(PersonalOrder.contract_key)
        .outerjoin(PersonalFill, linked)
        .where(
            *scope,
            or_(
                PersonalFill.executed_at >= start,
                PersonalOrder.created_at.between(start, now),
                PersonalOrder.submitted_at.between(start, now),
                PersonalOrder.terminal_at.between(start, now),
                PersonalOrder.last_broker_sync_at.between(start, now),
            ),
        )
    )
    query = (
        select(PersonalOrder, PersonalFill)
        .outerjoin(PersonalFill, linked)
        .where(*scope, PersonalOrder.contract_key.in_(touched))
        .execution_options(populate_existing=True)
    )
    chains = defaultdict(dict)
    for order, fill in await session.execute(query):
        _, fills = chains[order.contract_key].setdefault(order.id, (order, []))
        if fill is not None:
            fills.append(fill)

    uncertain = False
    closes = []
    for orders in chains.values():
        try:
            result = _settle(orders, now)
        except _Unverified:
            uncertain = True
            continue
        if result and result[0] >= start:
            closes.append(result)
    streak = 0
    previous = None
    for stamp, loss in sorted(closes):
        # Broker stamps can have only second precision. Never choose an arbitrary
        # ordering of contradictory outcomes to clear a possible loss streak.
        if previous == (stamp, not loss):
            uncertain = True
        if streak < 2:
            streak = streak + 1 if loss else 0
        previous = (stamp, loss)
    reason = _UNVERIFIED if uncertain else _LIMIT if streak >= 2 else None
    return DailyLossGuard(bool(reason), streak, reason, len(closes))
