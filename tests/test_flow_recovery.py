"""Receipt recovery and owner-only reminders, offline with synthetic snapshots."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.db.base import Base
from app.db.models import GuildConfig, PersonalExecutionEvent, PersonalFill, PersonalOrder
from app.db.session import Database
from app.domain.personal_execution import (
    PersonalBrokerEnvironment,
    PersonalExecutionMode,
    PersonalExecutionPolicy,
)
from app.integrations.moomoo_personal_execution import (
    BrokerAccount,
    BrokerFill,
    BrokerOrder,
    BrokerPosition,
)
from app.services import personal_execution as pe

pytestmark = pytest.mark.asyncio
NOW = datetime(2026, 10, 7, 16, 30, tzinfo=UTC)
CODE = "US.TEST261009C100000"
HELD = BrokerPosition(CODE, 2, 2, D("1.00"), D("1.10"), None)


@pytest_asyncio.fixture
async def desk(monkeypatch):
    db = Database("sqlite+aiosqlite:///:memory:")
    async with db.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with db.session() as session:
        session.add(GuildConfig(guild_id=1))
        await session.commit()
    clock = [NOW]
    monkeypatch.setattr(pe, "utc_now", lambda: clock[0])
    broker = AsyncMock()
    broker.environment = PersonalBrokerEnvironment.REAL
    broker.execution_mode = PersonalExecutionMode.LIVE
    broker.read_account.side_effect = lambda: BrokerAccount(
        "test", D(1000), D(800), D(800), clock[0]
    )
    broker.read_positions.return_value = ()
    broker.read_fills.return_value = ()
    broker.read_orders.return_value = ()

    def service():
        return pe.PersonalExecutionService(
            db,
            broker,
            guild_id=1,
            owner_user_id=2,
            flow_only=True,
            execution_mode=broker.execution_mode,
            broker_environment=broker.environment,
            policy=PersonalExecutionPolicy(),
            production_start_date=date(2026, 1, 1),
        )

    try:
        yield SimpleNamespace(db=db, broker=broker, clock=clock, make=service, svc=service())
        broker.place_limit_order.assert_not_awaited()
    finally:
        await db.dispose()


async def add(desk, purpose="FLOW_ENTRY", **kw):
    data = dict(
        guild_id=1,
        account_ref="test",
        contract_key="chain",
        broker_contract_code=CODE,
        purpose=purpose,
        axis_owned=True,
        side="BUY" if purpose in {"ENTRY", "FLOW_ENTRY", "FLOW_ADD"} else "SELL",
        execution_mode="LIVE",
        broker_environment="REAL",
        idempotency_key=pe._hash_key(purpose),
        quantity=2,
        filled_quantity=0,
        limit_price=D("1.00"),
        status="PENDING",
        created_at=NOW - timedelta(minutes=2),
    )
    async with desk.db.session() as session:
        row = PersonalOrder(**(data | kw))
        session.add(row)
        await session.commit()
        return row


async def get(desk, order):
    async with desk.db.session() as session:
        return await session.get(PersonalOrder, order.id)


async def alerts(desk):
    async with desk.db.session() as session:
        return (
            await session.scalars(
                select(PersonalExecutionEvent)
                .where(PersonalExecutionEvent.event_type == "FLOW_CHECK_REQUIRED")
                .order_by(PersonalExecutionEvent.created_at)
            )
        ).all()


def remote(row, *, status="SUBMITTED", filled=0):
    return BrokerOrder(
        row.broker_order_id or "recovered",
        CODE,
        row.side,
        row.quantity,
        filled,
        row.limit_price,
        D(1) if filled else None,
        status,
        f"AXIS-{row.purpose}-{row.idempotency_key[:12]}",
        NOW - timedelta(seconds=10),
    )


def fill(order):
    return BrokerFill(
        "fill",
        order.broker_order_id,
        CODE,
        order.side,
        order.filled_quantity,
        D(1),
        order.updated_at,
    )


async def test_lost_ack_unique_match_survives_restart_and_never_manufactures_fills(desk):
    order = await add(desk)
    broker = desk.broker
    ack = remote(order)
    broker.read_orders.return_value = (ack,)
    await desk.svc.reconcile()
    current = await get(desk, order)
    assert current.broker_order_id == "recovered" and current.status == "SUBMITTED"
    assert current.filled_quantity == 0 and current.submitted_at is None
    done = remote(order, status="FILLED", filled=2)
    broker.read_orders.return_value = (done,)
    broker.read_positions.return_value = (HELD,)
    await desk.svc.reconcile()
    assert (await get(desk, order)).status == "SUBMITTED"
    assert (await alerts(desk))[0].payload["reason"] == "FLOW_FILL_MISMATCH"
    broker.read_fills.return_value = (fill(done),)
    await desk.make().reconcile()
    await desk.make().reconcile()
    assert (await get(desk, order)).filled_quantity == 2
    async with desk.db.session() as session:
        saved = (await session.scalars(select(PersonalFill))).one()
        assert saved.personal_order_id == order.id and saved.quantity == 2
    broker.cancel_order.assert_not_awaited()


@pytest.mark.parametrize(
    "scenario",
    [
        "missing",
        "wrong_tag",
        "wrong_quantity",
        "wrong_side",
        "wrong_limit",
        "wrong_contract",
        "prior",
        "future",
        "two_remote",
        "local_prefix",
        "other_owner",
        "bad_fill",
        "missing_fill",
        "duplicate_fill",
    ],
)
async def test_missing_or_nonunique_ack_never_relaxes_identity_checks(desk, scenario):
    order = await add(desk, expires_at=NOW - timedelta(seconds=5))
    ack = remote(order)
    bad = {
        "wrong_tag": dict(remark="manual"),
        "wrong_quantity": dict(quantity=1),
        "wrong_side": dict(side="SELL"),
        "wrong_limit": dict(limit_price=D(2)),
        "wrong_contract": dict(contract_code="US.OTHER261009C100000"),
        "prior": dict(updated_at=NOW - timedelta(hours=1)),
        "future": dict(updated_at=NOW + timedelta(seconds=1)),
    }
    snapshots = (replace(ack, **bad.get(scenario, {})),)
    expected = "FLOW_ACK_AMBIGUOUS"
    if scenario == "missing":
        snapshots = ()
    if scenario in {"missing", "wrong_tag"}:
        expected = "FLOW_ACK_MISSING"
    if scenario == "two_remote":
        snapshots = (ack, replace(ack, broker_order_id="different"))
    if scenario == "local_prefix":
        await add(desk, idempotency_key=order.idempotency_key[:12] + "other")
    if scenario == "other_owner":
        await add(desk, "ENTRY", broker_order_id=ack.broker_order_id, axis_owned=False)
    if scenario in {"bad_fill", "missing_fill", "duplicate_fill"}:
        done = remote(order, status="FILLED", filled=2)
        snapshots = (done,)
        expected = "FLOW_FILL_MISMATCH"
        if scenario == "bad_fill":
            desk.broker.read_fills.return_value = (replace(fill(done), fill_price=D("0.9")),)
        if scenario == "duplicate_fill":
            desk.broker.read_fills.return_value = (fill(done), fill(done))
    desk.broker.read_orders.return_value = snapshots
    await desk.svc.reconcile()
    await desk.make().reconcile()
    current = await get(desk, order)
    assert current.broker_order_id is None and current.status == "PENDING"
    assert not current.filled_quantity
    assert (await alerts(desk))[0].payload["reason"] == expected
    desk.broker.cancel_order.assert_not_awaited()


async def test_flow_expiry_excludes_legacy_and_dry_and_other_accounts(desk):
    rows = []
    for purpose, key, overrides in (
        ("ENTRY", "legacy", {}),
        ("FLOW_ENTRY", "dry", dict(execution_mode="DRY_RUN")),
        ("FLOW_ENTRY", "other", dict(account_ref="other")),
        ("FLOW_ENTRY", "paper", dict(broker_environment="SIMULATE")),
        ("FLOW_ADD", "live", {}),
    ):
        order = await add(
            desk,
            purpose,
            idempotency_key=pe._hash_key(key),
            broker_order_id=key,
            status="SUBMITTED",
            submitted_at=NOW - timedelta(minutes=2),
            expires_at=NOW - timedelta(seconds=5),
            **overrides,
        )
        rows.append(remote(order))
    desk.broker.read_orders.return_value = tuple(rows)
    await desk.svc.reconcile()
    await desk.make().reconcile()
    desk.broker.cancel_order.assert_awaited_once_with("live")
    assert not await alerts(desk)


@pytest.mark.parametrize(
    "status", ["FAILED", "REJECTED", "CANCELLED", "PARTIALLY_FILLED", "SUBMITTED"]
)
async def test_unfilled_exit_repeats_privately_until_flat_without_resubmitting(desk, status):
    await add(desk, status="FILLED", filled_quantity=2, broker_order_id="b")
    failed = status == "FAILED"
    row = await add(
        desk,
        "FLOW_EXIT",
        status="FAILED" if failed else "SUBMITTED",
        broker_order_id=None if failed else "s",
        created_at=NOW - timedelta(seconds=40),
    )
    broker = desk.broker
    n = int(status in {"PARTIALLY_FILLED", "CANCELLED"})
    sell = remote(row, status=status, filled=n)
    broker.read_orders.return_value = () if failed else (sell,)
    broker.read_fills.return_value = (fill(sell),) if n else ()
    broker.read_positions.return_value = (replace(HELD, quantity=2 - n, sellable_quantity=2 - n),)
    await desk.svc.reconcile()
    desk.clock[0] += timedelta(minutes=4)
    await desk.make().reconcile()
    (initial,) = await alerts(desk)
    assert initial.payload["reason"] == "FLOW_EXIT_UNFILLED"
    assert initial.personal_order_id == row.id
    desk.clock[0] += timedelta(minutes=1)
    await desk.make().reconcile()
    assert len(await alerts(desk)) == 2
    broker.read_positions.return_value = ()
    if status in {"SUBMITTED", "PARTIALLY_FILLED"}:
        done = remote(row, status="FILLED", filled=2)
        broker.read_orders.return_value = (done,)
        broker.read_fills.return_value = (fill(done),)
    desk.clock[0] += timedelta(minutes=6)
    await desk.make().reconcile()
    assert len(await alerts(desk)) == 2
    broker.cancel_order.assert_not_awaited()


async def test_exit_blocked_before_reservation_repeats_only_for_original_live_chain(desk):
    order = await add(desk, status="FILLED", filled_quantity=2, broker_order_id="open")
    async with desk.db.session() as session:
        await desk.svc._event(
            session,
            event_key="blocked",
            event_type="FLOW_CHECK_REQUIRED",
            payload={"action": "EXIT", "reason": "FLOW_STALE_SNAPSHOT", "mode": "LIVE"},
            order_id=order.id,
        )
        await session.commit()
    desk.broker.read_positions.return_value = (HELD,)
    await desk.svc.reconcile()
    assert len(await alerts(desk)) == 1
    desk.clock[0] += timedelta(minutes=5)
    await desk.make().reconcile()
    assert (await alerts(desk))[-1].payload["reason"] == "FLOW_EXIT_UNFILLED"
    await add(desk, "FLOW_EXIT", status="FILLED", filled_quantity=2, broker_order_id="close")
    # A new manual position in the same contract must not renew a closed chain.
    desk.clock[0] += timedelta(minutes=5)
    await desk.make().reconcile()
    assert len(await alerts(desk)) == 2


async def test_live_restart_ignores_dry_orders_fills_and_events_without_erasing_them(desk):
    desk.broker.execution_mode = PersonalExecutionMode.DRY_RUN
    mock = desk.make()
    await mock.reconcile()
    prior = await add(
        desk,
        execution_mode="DRY_RUN",
        broker_order_id="old",
        status="FILLED",
        filled_quantity=2,
        idempotency_key="old-dry",
    )
    await add(desk, "FLOW_EXIT", execution_mode="DRY_RUN")
    async with desk.db.session() as session:
        await mock._event(
            session,
            event_key="paper-order",
            event_type="FLOW_DRY_RUN",
            payload={"action": "ENTRY"},
            order_id=prior.id,
        )
        await mock._event(
            session,
            event_key="paper-alert",
            event_type="FLOW_CHECK_REQUIRED",
            payload={"action": "EXIT"},
        )
        session.add(
            PersonalFill(
                guild_id=1,
                personal_order_id=prior.id,
                account_ref="test",
                broker_fill_id="old-dry-fill",
                contract_key=CODE,
                side="BUY",
                quantity=2,
                fill_price=D(1),
                cash_amount=D(200),
                execution_source="AXIS",
                executed_at=NOW,
            )
        )
        await session.commit()
    assert len(await mock.pending_events()) == 2
    desk.broker.execution_mode = PersonalExecutionMode.LIVE
    svc = desk.make()
    desk.broker.read_positions.return_value = (HELD,)
    await svc.reconcile()
    status = await svc.status()
    assert status.pause_auto_management and status.pause_new_entries
    assert status.active_positions == status.active_orders == 0
    assert not await svc.orders()
    assert not await svc.pending_events()
    async with desk.db.session() as session:
        await svc._event(session, event_key="started", event_type="FLOW_LIVE_STARTED", payload={})
        await session.commit()
    (event,) = await svc.pending_events()
    assert event.event_type == "FLOW_LIVE_STARTED"
    assert (await get(desk, prior)).filled_quantity == 2
    desk.broker.cancel_order.assert_not_awaited()


async def test_recovered_buy_can_only_expire_after_unique_verified_snapshot(desk):
    order = await add(desk, expires_at=NOW - timedelta(seconds=15))
    part = remote(order, status="PARTIALLY_FILLED", filled=1)
    desk.broker.read_orders.return_value = (part,)
    await desk.svc.reconcile()
    desk.broker.cancel_order.assert_not_awaited()
    desk.broker.read_fills.return_value = (fill(part),)
    await desk.make().reconcile()
    await desk.make().reconcile()
    desk.broker.cancel_order.assert_awaited_once_with(part.broker_order_id)
    refreshed = await get(desk, order)
    assert refreshed.filled_quantity == 1 and refreshed.last_error_code == "CANCEL_REQUESTED"


async def test_incomplete_fast_sync_never_claims_a_missing_order_id(desk):
    order = await add(desk)
    ack = remote(order)
    async with desk.db.session() as session:
        await desk.svc._sync_orders(session, "test", (ack,), NOW, broker_fills=())
        await session.commit()
    assert (await get(desk, order)).broker_order_id is None
    desk.broker.cancel_order.assert_not_awaited()
