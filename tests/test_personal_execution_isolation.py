"""Offline safety drills. No OpenD session, real funds or persistent data."""

from __future__ import annotations

import sqlite3
import uuid
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.db.base import Base
from app.db.models import GuildConfig, PersonalFill, PersonalOrder, PersonalPosition
from app.db.session import Database
from app.domain.personal_execution import (
    PersonalBrokerEnvironment as Environment,
)
from app.domain.personal_execution import (
    PersonalExecutionMode as Mode,
)
from app.domain.personal_execution import (
    PersonalExecutionPolicy,
    PersonalQuote,
)
from app.integrations.moomoo_personal_execution import (
    BrokerAccount,
    BrokerFill,
    BrokerOrder,
    BrokerPosition,
)
from app.services import personal_execution as pe

pytestmark = pytest.mark.asyncio
NOW = datetime(2026, 10, 7, 16, 0, tzinfo=UTC)
CODE = "US.TEST261218C100000"
POSITION = BrokerPosition(CODE, 2, 2, D("2"), D("1.20"), None)


class OfflineBroker:
    def __init__(self, *, live=False):
        self.environment = Environment.REAL if live else Environment.SIMULATE
        self.execution_mode = Mode.LIVE if live else Mode.DRY_RUN
        self.account = BrokerAccount("acct_test", D(4000), D(1000), D(1000), NOW)
        self.positions = (POSITION,)
        self.orders = ()
        self.fills = ()
        self.cancelled = []
        self.quotes = 0

    async def read_account(self):
        return self.account

    async def read_positions(self):
        return self.positions

    async def read_orders(self):
        return self.orders

    async def read_fills(self):
        assert self.environment is Environment.REAL, "SIMULATE does not expose real fills"
        return self.fills

    async def read_quote(self, contract_code):
        self.quotes += 1
        return PersonalQuote(contract_code, D("1.20"), D("1.25"), D("1.22"), NOW)

    async def place_limit_order(self, **kwargs):
        raise AssertionError("unexpected write")

    async def cancel_order(self, broker_order_id):
        assert self.execution_mode is Mode.LIVE and self.environment is Environment.REAL
        self.cancelled.append(broker_order_id)


def service(db, broker):
    return pe.PersonalExecutionService(
        db,
        broker,
        guild_id=1,
        owner_user_id=2,
        execution_mode=broker.execution_mode,
        broker_environment=broker.environment,
        policy=PersonalExecutionPolicy(),
        production_start_date=date(2026, 1, 1),
    )


async def toggle(svc, *controls):
    await svc.ensure_settings()
    for name in controls:
        await svc.update_toggle(name, actor_user_id=2)


@pytest_asyncio.fixture
async def db(tmp_path, monkeypatch):
    monkeypatch.setattr(pe, "utc_now", lambda: NOW)
    database = Database(f"sqlite+aiosqlite:///{tmp_path / 'before.sqlite'}")
    try:
        async with database.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with database.session() as session:
            session.add_all([GuildConfig(guild_id=1), GuildConfig(guild_id=10)])
            await session.commit()
        yield database
    finally:
        await database.dispose()


async def rows(db, model):
    async with db.session() as session:
        return (await session.scalars(select(model))).all()


async def seed_order(db, key, **overrides):
    submitted = NOW - timedelta(minutes=10)
    data = dict(
        guild_id=1,
        account_ref="acct_test",
        contract_key=CODE,
        broker_contract_code=CODE,
        purpose="ENTRY",
        side="BUY",
        quantity=2,
        filled_quantity=0,
        idempotency_key=key,
        execution_mode="LIVE",
        broker_environment="REAL",
        status="SUBMITTED",
        broker_order_id=key,
        limit_price=D("2"),
        created_at=submitted,
        submitted_at=submitted,
        expires_at=NOW - timedelta(minutes=1),
        axis_owned=True,
    )
    async with db.session() as session:
        session.add(PersonalOrder(**(data | overrides)))
        await session.commit()
    return BrokerOrder(
        key, CODE, "BUY", 2, 0, D("2"), None, "SUBMITTED", f"AXIS-ENTRY-{key[:12]}", NOW
    )


async def test_kill_switch_survives_sqlite_backup_restore_and_restarts(db, tmp_path):
    svc = service(db, OfflineBroker())
    await toggle(
        svc,
        "manual_position_sync_enabled",
        "auto_risk_management_enabled",
        "auto_follow_enabled",
        "pause_auto_management",
        "pause_new_entries",
    )
    await svc.reconcile()
    assert not await rows(db, PersonalOrder)
    assert svc.broker.quotes == 0
    assert len(await rows(db, PersonalPosition)) == 1
    await db.dispose()

    copy = tmp_path / "restored.sqlite"
    with sqlite3.connect(tmp_path / "before.sqlite") as source, sqlite3.connect(copy) as dest:
        source.backup(dest)
    restored = Database(f"sqlite+aiosqlite:///{copy}")
    try:
        svc = service(restored, OfflineBroker())
        outcome = await svc.prepare_publication(
            uuid.uuid4(), published_entry=D(2), actor_user_id=2, force_follow=True
        )
        assert outcome.code == "NEW_ENTRIES_PAUSED"
        await svc.reconcile()
        await svc.evaluate_positions()
        assert svc.broker.quotes == 0
        assert not await rows(restored, PersonalOrder)
        with pytest.raises(pe.PersonalExecutionError, match="OWNER_ONLY"):
            await svc.update_toggle("pause_auto_management", actor_user_id=999)
        await toggle(svc, "pause_auto_management")
        await svc.reconcile()
        await service(restored, OfflineBroker()).reconcile()
        (order,) = await rows(restored, PersonalOrder)
        assert (order.side, order.quantity, order.purpose) == ("SELL", 2, "STOP_EXIT")
        assert (order.status, order.execution_mode, order.broker_environment) == (
            "DRY_RUN_VALIDATED",
            "DRY_RUN",
            "SIMULATE",
        )
        assert not await rows(restored, PersonalFill)
    finally:
        await restored.dispose()


@pytest.mark.parametrize(
    ("reason", "error"),
    [
        ("reserved", "POSITION_NOT_SELLABLE"),
        ("broker_pending", "BROKER_ORDER_UNRESOLVED"),
        ("local_pending", "PERSONAL_SELL_UNRESOLVED"),
        ("unknown_outcome", "PERSONAL_SELL_UNRESOLVED"),
    ],
)
async def test_risk_never_sells_unavailable_or_already_reserved_quantity(db, reason, error):
    broker = OfflineBroker()
    svc = service(db, broker)
    await toggle(svc, "manual_position_sync_enabled", "auto_risk_management_enabled")
    if reason == "reserved":
        broker.positions = (replace(POSITION, sellable_quantity=1),)
    elif reason == "broker_pending":
        broker.orders = (
            BrokerOrder("pending", CODE, "SELL", 1, 0, D("1"), None, "SUBMITTED", None, NOW),
        )
    else:
        await seed_order(
            db,
            "unresolved",
            execution_mode="DRY_RUN",
            broker_environment="SIMULATE",
            purpose="STOP_EXIT",
            side="SELL",
            status="PENDING" if reason == "local_pending" else "FAILED",
        )
    with pytest.raises(pe.PersonalExecutionError, match=error):
        await svc.reconcile()
    assert all(row.broker_order_id == "unresolved" for row in await rows(db, PersonalOrder))
    assert not broker.cancelled


async def test_expiry_only_cancels_exact_scoped_open_entry_once(db):
    broker = OfflineBroker(live=True)
    broker.positions = ()
    svc = service(db, broker)
    expected = await seed_order(db, "valid")
    orders = [expected]
    for key, overrides in {
        "dry": dict(execution_mode="DRY_RUN"),
        "paper": dict(broker_environment="SIMULATE"),
        "other": dict(account_ref="other"),
        "guild": dict(guild_id=10),
        "manual": dict(axis_owned=False),
        "yesterday": dict(submitted_at=NOW - timedelta(days=1)),
        "terminal": dict(status="CANCELLED"),
        "early": dict(expires_at=NOW + timedelta(seconds=1)),
        "sale": dict(purpose="STOP_EXIT", side="SELL"),
    }.items():
        orders.append(await seed_order(db, key, **overrides))
    await seed_order(db, "missing")
    for key, overrides in {
        "wrong_tag": dict(remark="AXIS-531-different"),
        "wrong_qty": dict(quantity=1),
        "wrong_code": dict(contract_code="US.OTHER261218C100000"),
        "wrong_side": dict(side="SELL"),
        "wrong_price": dict(limit_price=D("1.5")),
        "done": dict(status="CANCELLED"),
    }.items():
        orders.append(replace(await seed_order(db, key), **overrides))
    broker.orders = tuple(orders)
    await svc.reconcile()
    await svc.reconcile()
    assert broker.cancelled == ["valid"]
    orders_by_id = {o.broker_order_id: o for o in await rows(db, PersonalOrder)}
    assert orders_by_id["valid"].last_error_code == "CANCEL_REQUESTED"
    assert orders_by_id["valid"].status == "SUBMITTED"
    assert not orders_by_id["valid"].terminal_at
    broker.orders = (replace(expected, status="CANCELLED"),)
    await svc.reconcile()
    assert broker.cancelled == ["valid"]
    assert (
        next(o for o in await rows(db, PersonalOrder) if o.broker_order_id == "valid").status
        == "CANCELLED"
    )


@pytest.mark.parametrize("scenario", ["historic", "reopened", "paper", "foreign", "unmatched"])
async def test_no_takeover_of_manual_or_unverified_holdings(db, scenario):
    broker = OfflineBroker(live=True)
    svc = service(db, broker)
    await toggle(svc, "auto_risk_management_enabled")
    args = {
        "historic": dict(status="FILLED", filled_quantity=2),
        "reopened": {},
        "paper": dict(broker_environment="SIMULATE"),
        "foreign": dict(account_ref="other"),
        "unmatched": {},
    }[scenario]
    entry = await seed_order(
        db, "old", linked_trade_id=uuid.uuid4(), linked_publication_id=uuid.uuid4(), **args
    )
    broker.orders = (replace(entry, status="FILLED", filled_quantity=2, average_fill_price=D(2)),)
    buy = BrokerFill("original", "old", CODE, "BUY", 2, D(2), NOW - timedelta(minutes=7))
    if scenario == "reopened":
        broker.fills = (
            buy,
            replace(
                buy,
                broker_fill_id="close",
                broker_order_id="out",
                side="SELL",
                executed_at=NOW - timedelta(minutes=5),
            ),
            replace(
                buy,
                broker_fill_id="manual",
                broker_order_id="new",
                executed_at=NOW - timedelta(minutes=1),
            ),
        )
    else:
        broker.fills = () if scenario == "unmatched" else (buy,)
    await svc.reconcile()
    assert not await rows(db, PersonalPosition)
    await toggle(svc, "manual_position_sync_enabled")
    await svc.reconcile()
    (position,) = await rows(db, PersonalPosition)
    assert position.source == "MANUAL_MOOMOO"
    assert broker.quotes == 0 and not broker.cancelled
    assert all(row.side == "BUY" for row in await rows(db, PersonalOrder))


async def test_environment_switch_disarms_and_account_mismatch_fails_closed(db):
    svc = service(db, OfflineBroker())
    await toggle(
        svc, "auto_follow_enabled", "auto_risk_management_enabled", "manual_position_sync_enabled"
    )
    await svc.reconcile()
    broker = OfflineBroker(live=True)
    new_svc = service(db, broker)
    setting = await new_svc.ensure_settings()
    assert setting.pause_new_entries and setting.pause_auto_management
    assert not setting.auto_follow_enabled and not setting.auto_risk_management_enabled
    assert not setting.manual_position_sync_enabled and setting.account_ref is None
    await new_svc.reconcile()
    broker.account = replace(broker.account, account_ref="other")
    with pytest.raises(pe.PersonalExecutionError, match="PERSONAL_EXECUTION_SCOPE_MISMATCH"):
        await new_svc.reconcile()
    (order,) = await rows(db, PersonalOrder)
    assert order.execution_mode == "DRY_RUN" and order.broker_environment == "SIMULATE"
    assert order.status == "DRY_RUN_VALIDATED" and not broker.cancelled


@pytest.mark.parametrize("purpose", ["FLOW_ENTRY", "FLOW_ADD"])
async def test_flow_reserves_contract_but_never_becomes_legacy_inventory(db, purpose):
    broker = OfflineBroker(live=True)
    svc = service(db, broker)
    await toggle(svc, "auto_risk_management_enabled", "manual_position_sync_enabled")
    pending = await seed_order(db, "flow", purpose=purpose)
    pending = replace(pending, remark=f"AXIS-{purpose}-flow")
    broker.orders = (pending,)
    await svc.reconcile()
    assert broker.cancelled == ["flow"]
    assert not await rows(db, PersonalPosition)
    assert not await rows(db, PersonalFill)

    # A racing completion can arrive after the cancellation request. The order
    # and fill belong to FLOW alone, never to the legacy risk coordinator.
    broker.orders = (replace(pending, status="FILLED", filled_quantity=2, average_fill_price=D(2)),)
    broker.fills = (BrokerFill("flow-fill", "flow", CODE, "BUY", 2, D(2), NOW),)
    await svc.reconcile()
    assert not await rows(db, PersonalPosition)
    (order,) = await rows(db, PersonalOrder)
    (fill,) = await rows(db, PersonalFill)
    assert order.status == "FILLED" and order.personal_position_id is None
    assert fill.personal_order_id == order.id and fill.personal_position_id is None
    broker.orders = broker.fills = ()
    await service(db, broker).reconcile()
    assert not await rows(db, PersonalPosition)
    assert not broker.quotes and broker.cancelled == ["flow"]


async def test_disabled_sync_leaves_old_manual_position_untouched(db):
    broker = OfflineBroker(live=True)
    svc = service(db, broker)
    await toggle(svc, "manual_position_sync_enabled")
    await svc.reconcile()
    await toggle(svc, "manual_position_sync_enabled", "auto_risk_management_enabled")
    broker.positions = (replace(POSITION, quantity=3),)
    broker.fills = (BrokerFill("manual", "manual-in", CODE, "BUY", 1, D(2), NOW),)
    await svc.reconcile()
    (position,) = await rows(db, PersonalPosition)
    assert position.quantity == 2 and position.source == "MANUAL_MOOMOO"
    assert not await rows(db, PersonalFill)
    assert not await rows(db, PersonalOrder)
    assert broker.quotes == 0 and not broker.cancelled


async def test_account_adapter_must_explicitly_match_live_environment(db):
    broker = OfflineBroker(live=True)
    svc = service(db, broker)
    broker.environment = Environment.SIMULATE
    with pytest.raises(pe.PersonalExecutionError, match="PERSONAL_EXECUTION_SCOPE_MISMATCH"):
        await svc.reconcile()
    del broker.environment
    with pytest.raises(pe.PersonalExecutionError, match="PERSONAL_EXECUTION_SCOPE_MISMATCH"):
        await svc.reconcile()
    assert not await rows(db, PersonalOrder)
    assert not await rows(db, PersonalPosition)
