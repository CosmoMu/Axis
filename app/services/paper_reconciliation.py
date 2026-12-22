"""Session-local checks for Moomoo SIMULATE, which lacks a per-execution feed."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from app.domain.personal_execution import ET, PersonalBrokerEnvironment, PersonalExecutionMode
from app.integrations.moomoo_personal_execution import (
    BrokerOrder,
    MoomooPersonalBroker,
    PaperSnapshot,
    PersonalBroker,
    PersonalBrokerError,
    _valid_id,
    validate_broker_order,
)

_TERMINAL = {"FILLED", "CANCELLED", "REJECTED"}


@dataclass(frozen=True, slots=True)
class PaperChange:
    """Change in gross quoted value. Excludes commissions and contract multipliers."""

    broker_order_id: str
    contract_code: str
    side: str
    quantity: int
    notional: Decimal


@dataclass(frozen=True, slots=True)
class PaperReport(PaperSnapshot):
    baseline: bool
    changes: tuple[PaperChange, ...]
    round_trips: frozenset[str]


def _change(order: BrokerOrder, previous: BrokerOrder | None) -> PaperChange | None:
    done = order.filled_quantity
    total = (order.average_fill_price or Decimal(0)) * done
    if previous:
        if (order.contract_code, order.side, order.quantity) != (
            previous.contract_code,
            previous.side,
            previous.quantity,
        ):
            raise PersonalBrokerError("PAPER_ORDER_CHANGED")
        if order.updated_at < previous.updated_at or done < previous.filled_quantity:
            raise PersonalBrokerError("PAPER_ORDER_REGRESSED")
        done -= previous.filled_quantity
        total -= (previous.average_fill_price or Decimal(0)) * previous.filled_quantity
        if previous.status in _TERMINAL and (done or previous.status != order.status):
            raise PersonalBrokerError("PAPER_TERMINAL_ORDER_CHANGED")
    if not done:
        if total:
            raise PersonalBrokerError("PAPER_VALUE_CHANGED_WITHOUT_QUANTITY")
        return None
    if total <= 0:
        raise PersonalBrokerError("PAPER_INVALID_INCREMENTAL_VALUE")
    return PaperChange(order.broker_order_id, order.contract_code, order.side, done, total)


class PaperReconciler:
    """A read-only observer. A new instance never infers activity before its baseline."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._previous: PaperSnapshot | None = None
        self._orders: dict[str, BrokerOrder] = {}
        self._qty: dict[str, int] = {}
        self._cycle: dict[str, frozenset[str]] = {}
        self._verified: set[tuple[str, str, str]] = set()

    async def sample(self, broker: PersonalBroker, *, context: Any = None) -> PaperReport:
        if (
            getattr(broker, "environment", None) is not PersonalBrokerEnvironment.SIMULATE
            or getattr(broker, "execution_mode", None) is not PersonalExecutionMode.DRY_RUN
        ):
            raise PersonalBrokerError("PAPER_REQUIRES_SIMULATE_DRY_RUN")
        async with self._lock:
            try:
                if isinstance(broker, MoomooPersonalBroker):
                    sample = await asyncio.to_thread(broker.paper_snapshot, context)
                else:
                    if context is not None:
                        raise PersonalBrokerError("PAPER_UNEXPECTED_CONTEXT")
                    account = await broker.read_account()
                    orders = await broker.read_orders()
                    positions = await broker.read_positions()
                    sample = PaperSnapshot(account, positions, orders)
                return self._observe(sample)
            except PersonalBrokerError:
                raise
            except Exception as exc:
                raise PersonalBrokerError("PAPER_SNAPSHOT_FAILED") from exc

    def completed(self, contract_code: str, buy_order_id: str, sell_order_id: str) -> bool:
        """Evidence for two specific observed orders, not authorization for real trading."""
        return (contract_code, buy_order_id, sell_order_id) in self._verified

    def _observe(self, snapshot: PaperSnapshot) -> PaperReport:
        account = snapshot.account
        if not account.account_ref or account.observed_at.tzinfo is None:
            raise PersonalBrokerError("PAPER_INVALID_ACCOUNT")
        if self._previous:
            last = self._previous.account
            if last.account_ref != account.account_ref:
                raise PersonalBrokerError("PAPER_ACCOUNT_CHANGED")
            if last.observed_at > account.observed_at:
                raise PersonalBrokerError("PAPER_STALE_SNAPSHOT")

        qty: dict[str, int] = {}
        for position in snapshot.positions:
            code = position.contract_code
            if (
                not _valid_id(code)
                or code in qty
                or type(position.quantity) is not int
                or position.quantity <= 0
                or not 0 <= position.sellable_quantity <= position.quantity
                or not position.average_cost.is_finite()
                or position.average_cost <= 0
            ):
                raise PersonalBrokerError("PAPER_INVALID_POSITION")
            qty[code] = position.quantity

        orders: dict[str, BrokerOrder] = {}
        for order in snapshot.orders:
            validate_broker_order(order, paper=True)
            if order.broker_order_id in orders:
                raise PersonalBrokerError("PAPER_DUPLICATE_ORDER_ID")
            orders[order.broker_order_id] = order
        # The current-day endpoint retires prior sessions' terminal orders. Never
        # forget a missing working order or infer a round trip across a gap.
        retired = self._orders.keys() - orders.keys()
        day = account.observed_at.astimezone(ET).date()
        for oid in retired:
            old = self._orders[oid]
            if old.status not in _TERMINAL or old.updated_at.astimezone(ET).date() >= day:
                raise PersonalBrokerError("PAPER_MISSING_ORDER")

        changes: list[PaperChange] = []
        cycles = {code: ids for code, ids in self._cycle.items() if ids.isdisjoint(retired)}
        closed = set()
        if self._previous is not None:
            # All-or-nothing: if the non-atomic API queries straddle a fill, retry
            # from the last good observation. Never create a balancing execution.
            expected = dict(self._qty)
            for oid, order in orders.items():
                change = _change(order, self._orders.get(oid))
                if change is None:
                    continue
                changes.append(change)
                code = change.contract_code
                sign = 1 if change.side == "BUY" else -1
                expected[code] = expected.get(code, 0) + sign * change.quantity
            if {code: n for code, n in expected.items() if n} != qty:
                raise PersonalBrokerError("PAPER_POSITION_MISMATCH")
            for code in {c.contract_code for c in changes}:
                increments = [c for c in changes if c.contract_code == code]
                if not self._qty.get(code) and all(c.side == "BUY" for c in increments):
                    cycles[code] = frozenset()
                if code not in cycles:
                    continue  # a pre-existing holding or unseen intra-poll round trip
                cycles[code] |= frozenset(c.broker_order_id for c in increments)
                if code not in qty:
                    ids = cycles.pop(code)
                    buy = [orders[i] for i in ids if orders[i].side == "BUY"]
                    sell = [orders[i] for i in ids if orders[i].side == "SELL"]
                    if (
                        len(buy) == len(sell) == 1
                        and buy[0].filled_quantity == sell[0].filled_quantity
                        and buy[0].status in _TERMINAL
                        and sell[0].status in _TERMINAL
                        and buy[0].updated_at <= sell[0].updated_at
                    ):
                        closed.add((code, buy[0].broker_order_id, sell[0].broker_order_id))

        baseline = self._previous is None
        self._previous, self._orders, self._qty, self._cycle = snapshot, orders, qty, cycles
        self._verified = {trip for trip in self._verified if retired.isdisjoint(trip[1:])} | closed
        return PaperReport(
            account,
            snapshot.positions,
            snapshot.orders,
            baseline,
            tuple(changes),
            frozenset(code for code, _, _ in self._verified),
        )
