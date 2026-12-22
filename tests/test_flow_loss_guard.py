"""Synthetic local ledger only. No OpenD, environment settings, or account access."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio

from app.db.base import Base
from app.db.models import GuildConfig, PersonalFill, PersonalOrder
from app.db.session import Database
from app.services.flow_loss_guard import DailyLossGuard, daily_loss_guard

pytestmark = pytest.mark.asyncio
NOW = datetime(2026, 12, 23, 2, tzinfo=UTC)  # still Dec 22 in New York
MIN = timedelta(minutes=1)
DAY = timedelta(days=1)
CODE = "US.TEST261224P100000"
LIMIT = "FLOW_DAILY_LOSS_LIMIT"
UNKNOWN = "FLOW_DAILY_LOSS_UNVERIFIED"


@pytest_asyncio.fixture
async def db():
    db = Database("sqlite+aiosqlite:///:memory:")
    async with db.engine.begin() as conn:
        await conn.run_sync(
            Base.metadata.create_all,
            tables=[GuildConfig.__table__, PersonalOrder.__table__, PersonalFill.__table__],
        )
    try:
        async with db.session() as session:
            session.add_all([GuildConfig(guild_id=1), GuildConfig(guild_id=2)])
            await session.commit()
        yield db
    finally:
        await db.dispose()


async def add(db, chain, action, stamp, prices, *, override=None, change_fill=None, missing=False):
    side = "BUY" if action in {"ENTRY", "ADD"} else "SELL"
    prices = list(map(Decimal, prices))
    uid = uuid4().hex
    order = PersonalOrder(
        **(
            dict(
                guild_id=1,
                account_ref="owner",
                contract_key=chain,
                broker_contract_code=CODE,
                purpose="FLOW_" + action,
                axis_owned=True,
                side=side,
                execution_mode="LIVE",
                broker_environment="REAL",
                idempotency_key=uid,
                broker_order_id=uid if prices else None,
                quantity=len(prices) or 1,
                filled_quantity=len(prices),
                average_fill_price=sum(prices) / len(prices) if prices else None,
                limit_price=Decimal("5") if side == "BUY" else Decimal(".1"),
                status="FILLED" if prices else "PENDING",
                created_at=stamp - MIN,
                submitted_at=stamp - MIN if prices else None,
                terminal_at=stamp if prices else None,
            )
            | (override or {})
        )
    )
    async with db.session() as session:
        session.add(order)
        await session.flush()
        for i, price in enumerate(prices):
            if missing and i == 0:
                continue
            session.add(
                PersonalFill(
                    **(
                        dict(
                            guild_id=order.guild_id,
                            account_ref=order.account_ref,
                            personal_order_id=order.id,
                            broker_fill_id=f"{uid}-{i}",
                            contract_key=CODE,
                            side=side,
                            quantity=1,
                            fill_price=price,
                            cash_amount=price * 100,
                            realized_pnl=Decimal("999"),  # never use legacy or manual P/L
                            execution_source="AXIS",
                            executed_at=stamp - timedelta(seconds=len(prices) - i - 1),
                        )
                        | (change_fill or {})
                    )
                )
            )
        await session.commit()
    return order


async def round_trip(db, chain, stamp, price=".80", *, entry=None, **kwargs):
    await add(db, chain, "ENTRY", entry or stamp - MIN, ["1"], **kwargs)
    await add(db, chain, "EXIT", stamp, [price], **kwargs)


async def read(db, now=NOW):
    # Use a fresh session and service instance every time, as on restart.
    async with db.session() as session:
        result = await daily_loss_guard(session, SimpleNamespace(guild_id=1), "owner", now)
        assert not (session.new or session.dirty or session.deleted)
        return result


async def test_cross_utc_midnight_fees_and_latch_survive_restart_until_midnight_et(db):
    await round_trip(db, "old", NOW - DAY)
    # Gross +$2, net -$0.01 after two $1 commissions and rounded sale fee.
    await round_trip(db, "first", NOW - 180 * MIN, "1.02", entry=NOW - DAY)
    assert await read(db) == DailyLossGuard(False, 1, None, 1)
    await round_trip(db, "second", NOW - 10 * MIN)
    assert await read(db) == DailyLossGuard(True, 2, LIMIT, 2)
    await round_trip(db, "later", NOW, "2")
    assert await read(db) == DailyLossGuard(True, 2, LIMIT, 3)
    assert await read(db, NOW + 3 * 60 * MIN) == DailyLossGuard(False, 0, None, 0)


async def test_close_order_not_insertion_order_and_break_even_resets(db):
    await round_trip(db, "last", NOW)
    await round_trip(db, "first", NOW - 20 * MIN)
    await round_trip(db, "second", NOW - 10 * MIN, "1.0201")
    assert await read(db) == DailyLossGuard(False, 1, None, 3)


async def test_split_fills_add_partials_and_partial_cancel_count_once_at_flat(db):
    await round_trip(db, "first", NOW - 30 * MIN)
    await add(
        db,
        "second",
        "ENTRY",
        NOW - 20 * MIN,
        ["1", "1.20"],
        override={"quantity": 3, "status": "CANCELLED"},
    )
    await add(db, "second", "ADD", NOW - 15 * MIN, ["1.40"])
    await add(db, "second", "TP1", NOW - 10 * MIN, ["1.55"])
    await add(db, "second", "TP2", NOW - 5 * MIN, ["1.20"])
    assert await read(db) == DailyLossGuard(False, 1, None, 1)
    await add(db, "second", "EXIT", NOW, [".80"])
    assert await read(db) == DailyLossGuard(True, 2, LIMIT, 2)


async def test_minimum_commission_is_per_broker_order_not_per_fill(db):
    await add(db, "x", "ENTRY", NOW - MIN, ["1", "1"])
    await add(db, "x", "EXIT", NOW, ["1", "1.03"])
    # +$3 gross, two 2-lot orders at $1.30 each plus SEC, still positive.
    assert await read(db) == DailyLossGuard(False, 0, None, 1)


async def test_only_live_real_owned_flow_in_this_guild_account(db):
    for i, change in enumerate(
        [
            {"guild_id": 2},
            {"account_ref": "other"},
            {"execution_mode": "DRY_RUN"},
            {"broker_environment": "SIMULATE"},
            {"axis_owned": False},
            {"purpose": "ENTRY"},
        ]
    ):
        await round_trip(db, str(i), NOW - i * MIN, override=change)
    await round_trip(db, "live", NOW - 20 * MIN)
    assert await read(db) == DailyLossGuard(False, 1, None, 1)


async def test_pending_reservation_zero_cancel_and_valid_open_chains_do_not_trigger(db):
    for status in ("PENDING", "CANCELLED", "EXPIRED", "REJECTED", "FAILED", "SUBMITTED"):
        await add(db, status, "ENTRY", NOW, [], override={"status": status})
    await add(
        db, "active", "ENTRY", NOW, ["1"], override={"quantity": 2, "status": "PARTIALLY_FILLED"}
    )
    await add(db, "active", "ADD", NOW, [])
    assert await read(db) == DailyLossGuard(False, 0, None, 0)


@pytest.mark.parametrize(
    "bad",
    [
        {"missing": True},
        {"override": {"filled_quantity": 2, "quantity": 2}},
        {"override": {"broker_order_id": None}},
        {"override": {"average_fill_price": Decimal("1.20")}},
        {"override": {"limit_price": Decimal("1.20")}},
        {"change_fill": {"side": "BUY"}},
        {"change_fill": {"guild_id": 2}},
        {"change_fill": {"account_ref": "other"}},
        {"change_fill": {"execution_source": "BROKER_MANUAL"}},
        {"change_fill": {"contract_key": "US.OTHER261224P100000"}},
        {"change_fill": {"executed_at": NOW + MIN}},
        {"change_fill": {"executed_at": NOW - 10 * MIN}},
    ],
)
async def test_unverified_closed_chain_fails_closed_not_a_new_count(db, bad):
    await add(db, "bad", "ENTRY", NOW - MIN, ["1"])
    await add(db, "bad", "EXIT", NOW, [".8"], **bad)
    assert await read(db) == DailyLossGuard(True, 0, UNKNOWN, 0)


async def test_no_netting_across_chains_or_resurrecting_old_incomplete_history(db):
    await round_trip(db, "yesterday", NOW - DAY, missing=True)
    assert await read(db) == DailyLossGuard(False, 0, None, 0)
    await add(db, "first", "ENTRY", NOW - MIN, ["1"])
    await add(db, "second", "EXIT", NOW, [".80"])
    assert await read(db) == DailyLossGuard(True, 0, UNKNOWN, 0)


async def test_unverified_old_entry_blocks_only_when_closed_today(db):
    await add(db, "overnight", "ENTRY", NOW - DAY, ["1"], missing=True)
    await add(db, "overnight", "EXIT", NOW, [".8"])
    assert await read(db) == DailyLossGuard(True, 0, UNKNOWN, 0)


async def test_inconclusive_same_second_mixed_closes_are_not_arbitrarily_sorted(db):
    await round_trip(db, "first", NOW - 5 * MIN)
    await round_trip(db, "loser", NOW)
    await round_trip(db, "winner", NOW, "2")
    result = await read(db)
    assert result.blocked and result.reason == UNKNOWN and result.closed == 3
