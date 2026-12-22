"""Exercise the private mirror using only a memory database and a fake Discord channel."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.bot.cogs.moomoo_activity import MoomooActivityCog
from app.bot.moomoo_activity_cards import activity_event_text
from app.db.base import Base
from app.db.models import GuildConfig, MoomooActivityFill
from app.db.session import Database
from app.integrations.moomoo_activity import ActivityFill, ActivityOrder, ActivitySnapshot
from app.services.moomoo_activity import MoomooActivityService

NOW = datetime(2026, 10, 16, 14, 5, tzinfo=UTC)
FIRST = ActivityFill(
    "masked-a",
    "fill-a",
    "order-xyz",
    "US.TEST261016C100000",
    "BUY",
    Decimal(1),
    Decimal("2.00"),
    NOW,
)
SECOND = replace(
    FIRST,
    broker_fill_id="fill-b",
    quantity=Decimal(3),
    fill_price=Decimal("2.40"),
    executed_at=NOW + timedelta(seconds=30),
)
ORDER = ActivityOrder(
    FIRST.account_ref,
    FIRST.broker_order_id,
    FIRST.instrument_code,
    "BUY",
    Decimal(4),
    Decimal(1),
    Decimal("8"),
    Decimal("9"),
    "PARTIALLY_FILLED",
    NOW,
)


class Channel:
    id = 110

    def __init__(self):
        self.messages = {}
        self.edits = []
        self.drop_response = False

    async def send(self, *, embed, nonce, allowed_mentions):
        assert nonce and len(nonce) <= 25
        assert not allowed_mentions.everyone
        for existing in self.messages.values():
            if existing.nonce == nonce:
                return existing

        async def edit(*, embed, allowed_mentions):
            assert not allowed_mentions.everyone
            self.edits.append(message.id)
            message.embeds = [embed]
            return message

        message = SimpleNamespace(
            channel=self,
            id=len(self.messages) + 1,
            author=SimpleNamespace(id=10),
            embeds=[embed],
            nonce=nonce,
            edit=edit,
        )
        self.messages[message.id] = message
        if self.drop_response:
            self.drop_response = False
            raise TimeoutError
        return message

    async def fetch_message(self, message_id):
        return self.messages[message_id]

    async def history(self, *, limit):
        for message in list(self.messages.values())[-limit:]:
            yield message


@pytest_asyncio.fixture
async def mirror():
    db = Database("sqlite+aiosqlite:///:memory:")
    async with db.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with db.session() as session:
        session.add(GuildConfig(guild_id=1))
        await session.commit()
    reader = AsyncMock()
    channel = Channel()

    def restart():
        cog = object.__new__(MoomooActivityCog)
        cog.bot = SimpleNamespace(user=SimpleNamespace(id=10))
        cog._channel = lambda: channel
        cog.service = MoomooActivityService(db, reader, guild_id=1)
        return cog

    async def poll(*fills, orders=()):
        # New cog and service for every poll. No in-memory receipt can carry across.
        cog = restart()
        reader.read_snapshot.return_value = ActivitySnapshot((), (), orders, fills, NOW)
        await cog.service.reconcile()
        return cog

    try:
        await poll()
        yield channel, poll
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_order_only_never_publishes_and_partial_updates_cumulative_fill_vwap(mirror):
    channel, poll = mirror
    cog = await poll(orders=(ORDER,))
    await cog._dispatch_pending()
    assert not channel.messages
    cog = await poll(FIRST, orders=(ORDER,))
    await cog._dispatch_pending()
    message = channel.messages[1]
    initial = message.embeds[0]
    assert "成交均价 $2" in initial.description
    assert "1 / 4 张" in initial.fields[0].value and "部分成交" in initial.fields[0].value
    # A new process, and only the latest execution was returned by the broker.
    final_order = replace(ORDER, filled_quantity=Decimal(4), status="FILLED")
    cog = await poll(SECOND, orders=(final_order,))
    (event,) = await cog.service.pending_events()
    assert event.message_id == message.id
    assert event.quantity == 4 and event.price == Decimal("2.3")
    assert "全部成交" in activity_event_text(event)
    await cog._dispatch_pending()
    assert channel.edits == [message.id] and len(channel.messages) == 1
    final = message.embeds[0]
    assert "成交均价 $2.3" in final.description
    assert "4 张" in final.fields[0].value and "全部成交" in final.fields[0].value
    for raw in ("masked-a", "order-xyz", "fill-a", message.nonce):
        assert raw not in str(final.to_dict())
    cog = await poll(FIRST, SECOND, orders=(final_order,))
    await cog._dispatch_pending()
    assert await cog.service.pending_events() == ()
    assert channel.edits == [message.id] and len(channel.messages) == 1


@pytest.mark.asyncio
async def test_filled_order_status_cannot_create_or_advance_a_fill_card(mirror):
    channel, poll = mirror
    reported_complete = replace(ORDER, filled_quantity=Decimal(4), status="FILLED")
    cog = await poll(orders=(reported_complete,))
    assert await cog.service.pending_events() == ()
    cog = await poll(FIRST, orders=(reported_complete,))
    (event,) = await cog.service.pending_events()
    assert (event.status, event.quantity, event.price) == ("PARTIALLY_FILLED", 1, 2)
    await cog._dispatch_pending()
    assert "部分成交" in channel.messages[1].embeds[0].fields[0].value


@pytest.mark.asyncio
async def test_same_second_independent_orders_and_unidentified_fills_never_collide(mirror):
    channel, poll = mirror
    others = [
        replace(FIRST, broker_fill_id="same", account_ref="other"),
        replace(FIRST, broker_fill_id="another", broker_order_id="another"),
        replace(FIRST, broker_fill_id="contract", instrument_code="US.TEST261016P100000"),
        replace(FIRST, broker_fill_id="sale", side="SELL"),
        replace(FIRST, broker_fill_id="missing", broker_order_id=None),
        replace(FIRST, broker_fill_id="zero-a", broker_order_id="0"),
        replace(FIRST, broker_fill_id="zero-b", broker_order_id="0"),
    ]
    cog = await poll(FIRST, *others)
    events = await cog.service.pending_events()
    assert len(events) == 1 + len(others)
    assert len({e.delivery_key for e in events}) == len(events)
    await cog._dispatch_pending()
    assert len(channel.messages) == len(events) and channel.edits == []
    cog = await poll(SECOND)
    (event,) = await cog.service.pending_events()
    assert event.quantity == 4 and event.price == Decimal("2.3")
    assert event.message_id
    await cog._dispatch_pending()
    assert len(channel.messages) == len(events)
    assert channel.edits == [event.message_id]


@pytest.mark.asyncio
async def test_lost_send_then_lost_edit_acknowledgement_is_safe_to_retry(mirror):
    channel, poll = mirror
    channel.drop_response = True
    cog = await poll(FIRST)
    with pytest.raises(TimeoutError):
        await cog._dispatch_pending()
    assert len(await cog.service.pending_events()) == 1
    cog = await poll(SECOND)
    cog.service.mark_notified = AsyncMock(side_effect=TimeoutError)
    with pytest.raises(TimeoutError):
        await cog._dispatch_pending()
    cog = await poll()
    await cog._dispatch_pending()
    assert len(channel.messages) == 1 and channel.edits == [1]
    assert "成交均价 $2.3" in channel.messages[1].embeds[0].description
    assert await cog.service.pending_events() == ()


@pytest.mark.asyncio
async def test_edit_rechecks_visibility_and_author_then_updates_sell_to_close(mirror):
    channel, poll = mirror
    cog = await poll(replace(FIRST, quantity=Decimal(4)))
    await cog._dispatch_pending()
    one = replace(
        FIRST,
        broker_order_id="exit",
        broker_fill_id="1",
        side="SELL",
        executed_at=NOW + timedelta(seconds=5),
    )
    two = replace(SECOND, broker_order_id="exit", broker_fill_id="2", side="SELL")
    cog = await poll(one)
    await cog._dispatch_pending()
    assert channel.messages[2].embeds[0].title.startswith("卖出")
    cog = await poll(two)
    channel.messages[2].author.id = 11
    with pytest.raises(PermissionError):
        await cog._dispatch_pending()
    channel.messages[2].author.id = 10

    async def change_access(message_id):
        def reject():
            raise PermissionError

        cog._channel = reject
        return channel.messages[message_id]

    channel.fetch_message = change_access
    with pytest.raises(PermissionError):
        await cog._dispatch_pending()
    del channel.fetch_message
    assert channel.edits == []
    async with cog.service.database.session() as session:
        pending = await session.scalars(
            select(MoomooActivityFill).where(MoomooActivityFill.notified_at.is_(None))
        )
        assert [row.broker_fill_id for row in pending] == ["2"]
    cog = await poll()
    await cog._dispatch_pending()
    assert len(channel.messages) == 2 and channel.edits == [2]
    final = channel.messages[2].embeds[0]
    assert final.title.startswith("清仓")
    assert "$2.3" in final.fields[0].value and "4 张" in final.fields[1].value
