from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.bot import flow_premarket as delivery
from app.bot.cogs.flow import FlowCog
from app.bot.flow_premarket_card import build_card, title
from app.db.models import GuildConfig, ScheduledJob
from app.db.session import Database
from app.domain.enums import JobStatus
from app.integrations.flow_premarket import DailyBar, MarketInput
from app.services.flow_opening import previous_session
from app.services.flow_premarket import plan
from app.services.trading_calendar import ET

MON = datetime(2026, 12, 21, 9, 15, tzinfo=ET)
IDS = {"guild_id": 1, "channels": {"flow_market": 101}}


def sample(now=MON, base=100.0):
    day = now.date()
    rows = []
    for _ in range(20):
        day = previous_session(day)
        rows.append(DailyBar(day, base + 3, base - 2, base))
    return MarketInput(tuple(reversed(rows)), base + 1, now)


@pytest.mark.parametrize("price", [90.0, 99.8, 100.0, 101.5, 110.0])
def test_both_paths_bracket_reference_with_two_distinct_targets(price):
    row = plan("SPY", replace(sample(), pre_price=price), MON)
    assert row.reference == price
    assert row.down[2] < row.down[1] < row.down[0] < price < row.up[0] < row.up[1] < row.up[2]
    if price == 101.5:
        assert row.up[0] == 103
        assert row.down[1] == 97.67


def test_stale_or_future_minutes_never_appear_as_fresh_or_as_index_data():
    data = sample()
    for stamp in (MON + timedelta(minutes=1), MON - timedelta(minutes=6), None):
        row = plan("QQQ", replace(data, pre_at=stamp), MON)
        assert row.reference == row.prior and row.pre_at is None
    assert plan("SPX", data, MON).pre_at is None
    assert plan("SPY", replace(data, bars=data.bars[:-1]), MON) is None
    assert plan("SPY", replace(data, bars=data.bars[:8] + data.bars[9:]), MON) is None
    assert plan("SPY", replace(data, bars=(*data.bars, DailyBar(MON.date(), 1, 1, 1))), MON) is None


def test_christmas_short_session_independent_index_and_no_template_prices():
    early = MON.replace(day=24)
    card = build_card({"SPY": sample(early), "QQQ": sample(early, 250)}, early)
    assert "13:00 ET 提前收市" in card.description
    assert "SPX 暂无" in card.description
    assert all("SPX" not in f.value for f in card.fields)
    assert "多头路径" in card.fields[0].name and "空头路径" in card.fields[1].name
    assert "核心观察位" in card.fields[2].name and "5 分钟" in card.fields[3].value
    assert "@everyone" not in str(card.to_dict())
    assert build_card({}, MON) is None
    assert build_card({"SPY": sample()}, MON.replace(day=25)) is None
    card = build_card({"SPY": sample(), "SPX": sample(MON, 7200)}, MON)
    assert "**SPX**　前收 7200" in card.description and "12/18" in card.description
    assert "SPX" in card.fields[0].value and "SPY" in card.fields[1].value
    assert "QQQ" not in card.fields[0].value


def test_window_observes_et_dst_short_sessions_and_market_holidays():
    assert delivery._due(MON.astimezone(UTC).astimezone(ET))
    assert delivery._due(MON.replace(month=7, day=6))
    assert delivery._due(MON.replace(day=24, minute=29))
    for stamp in (
        MON.replace(day=19),
        MON.replace(day=25),
        MON.replace(minute=14),
        MON.replace(minute=30),
    ):
        assert not delivery._due(stamp)


@pytest_asyncio.fixture
async def desk(monkeypatch):
    db = Database("sqlite+aiosqlite:///:memory:")
    async with db.engine.begin() as conn:
        await conn.run_sync(GuildConfig.__table__.create)
        await conn.run_sync(ScheduledJob.__table__.create)
    bot = MagicMock()
    room = MagicMock(id=101)
    room.guild.me.id = 123
    room.send = AsyncMock(return_value=SimpleNamespace(id=901))
    history = []

    async def messages(**kwargs):
        for item in history:
            yield item

    now = [MON]
    room.history = MagicMock(side_effect=messages)
    monkeypatch.setattr(delivery, "_now", lambda: now[0])
    monkeypatch.setattr(delivery, "private_room", MagicMock(return_value=room))
    monkeypatch.setattr(delivery, "fetch", AsyncMock(return_value={"SPY": sample()}))

    def new():
        return delivery.PremarketPlan(bot, db, IDS, "localhost", 11111)

    try:
        yield SimpleNamespace(db=db, bot=bot, new=new, room=room, now=now, history=history)
    finally:
        await db.dispose()


async def saved(db):
    async with db.session() as session:
        return list(await session.scalars(select(ScheduledJob)))


@pytest.mark.asyncio
async def test_actual_flow_tick_at_0915_writes_one_receipt_without_a_trading_session(desk):
    p = desk.new()
    cog = FlowCog(desk.bot, desk.db, IDS, AsyncMock(), premarket=p, trend_enabled=True)
    cog.checked = MON.date()
    await cog.tick(MON - timedelta(seconds=1))
    assert p._task is None
    await cog.tick(MON)
    await cog.tick(MON)
    await p._task
    await cog.tick(MON + timedelta(minutes=3))
    cog.feed.bars.assert_not_called()
    await cog.cog_unload()
    other = desk.new()
    other.schedule(MON.astimezone(UTC))
    await other._task
    desk.room.send.assert_awaited_once()
    delivery.fetch.assert_awaited_once()
    kwargs = desk.room.send.await_args.kwargs
    assert kwargs["allowed_mentions"].to_dict()["parse"] == []
    assert kwargs["embed"].title == title(MON.date())
    (job,) = await saved(desk.db)
    assert job.status == JobStatus.SUCCEEDED.value and job.payload["message_id"] == 901
    assert job.payload["channel_id"] == 101


@pytest.mark.asyncio
async def test_recover_uncertain_send_by_bot_and_date_only(desk):
    p = desk.new()
    msg = SimpleNamespace(
        author=desk.room.guild.me, webhook_id=None, embeds=[build_card({"SPY": sample()}, MON)]
    )
    desk.history.extend(
        [
            SimpleNamespace(author=MagicMock(id=2), webhook_id=None, embeds=msg.embeds),
            SimpleNamespace(author=msg.author, webhook_id=25, embeds=msg.embeds),
        ]
    )
    desk.room.send.side_effect = TimeoutError
    p.schedule(MON)
    await p._task
    assert not await saved(desk.db)
    msg.id = 999
    desk.history.append(msg)
    desk.now[0] = MON + timedelta(minutes=2)
    p.schedule(desk.now[0])
    await p._task
    assert (await saved(desk.db))[0].payload["message_id"] == 999
    desk.room.send.assert_awaited_once()


@pytest.mark.asyncio
async def test_market_data_retry_and_no_send_if_room_exposed_or_open_reached(desk):
    p = desk.new()
    delivery.fetch.side_effect = [{}, {"SPY": sample()}, {"SPY": sample()}]
    p.schedule(MON)
    await p._task
    p.schedule(MON + timedelta(seconds=58))
    delivery.fetch.assert_awaited_once()
    delivery.private_room.side_effect = [desk.room, PermissionError]
    desk.now[0] = MON.replace(minute=18)
    p.schedule(desk.now[0])
    await p._task
    assert delivery.private_room.call_count == 3
    delivery.private_room.side_effect = None

    async def delayed(*args):
        desk.now[0] = MON.replace(minute=30)
        return {"SPY": sample()}

    delivery.fetch.side_effect = delayed
    desk.now[0] = MON.replace(minute=29)
    p.schedule(desk.now[0])
    await p._task
    p.schedule(desk.now[0])
    desk.room.send.assert_not_called()
    assert not await saved(desk.db)
