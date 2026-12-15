"""Integration checks for the extra private option ledger. No network or brokerage."""

from dataclasses import replace
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
import pytest_asyncio

from app.bot.cogs import flow
from app.bot.flow_delivery import deliver, owner_dm
from app.config import Settings
from app.db.models import FlowSession, GuildConfig
from app.db.session import Database
from app.integrations.flow_quotes import SYMBOLS, FlowQuotes, OptionQuote, PollQuotes
from app.services.flow_strategy import Bar
from app.services.flow_weighted import ACTIVE, TREND
from app.services.trading_calendar import ET

MINUTE = timedelta(minutes=1)
NOW = datetime(2026, 12, 15, 10, 40, 8, tzinfo=ET)
STAMP = NOW.replace(second=0)
CLOSE = STAMP.replace(hour=16, minute=0)
BOOK = OptionQuote("US.AMD261218C100000", 1.95, 2, NOW, "AMD", date(2026, 12, 18), 100, "CALL")
IDS = {"guild_id": 1}
OWNER = 3


def fixture_bot():
    bot = MagicMock()
    bot.get_guild.return_value = SimpleNamespace(id=1, owner_id=OWNER)
    bot.user = SimpleNamespace(id=4)
    dm = MagicMock(spec=discord.DMChannel)
    dm.me = bot.user
    dm.recipients = [SimpleNamespace(id=OWNER, bot=False)]
    bot.create_dm = AsyncMock(return_value=dm)
    return bot, dm


def series(both=False):
    before = [Bar(STAMP - i * MINUTE, 100, 100.3, 99.7, 100, 1000) for i in range(69, 0, -1)]
    if not both:
        before[0] = replace(before[0], high=102, low=98)
    bars = {s: [*before, Bar(STAMP, 100, 100.3, 99.7, 100, 1000)] for s in SYMBOLS}
    bars["AMD"][-1] = Bar(STAMP, 100, 100.8, 99.9, 100.7, 1700)
    return bars


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "wrong", ["guild", "owner", "bot", "recipient", "group", "guild_channel", "machine"]
)
async def test_owner_dm_rejects_every_other_destination(wrong):
    bot, dm = fixture_bot()
    if wrong == "guild":
        bot.get_guild.return_value.id = 55
    elif wrong == "owner":
        bot.get_guild.return_value.owner_id = 22
    elif wrong == "bot":
        dm.me = SimpleNamespace(id=7)
    elif wrong == "recipient":
        dm.recipients[0].id = 22
    elif wrong == "group":
        dm.recipients.append(SimpleNamespace(id=7))
    elif wrong == "guild_channel":
        bot.create_dm.return_value = MagicMock(spec=discord.TextChannel)
    else:
        dm.recipients[0].bot = True
    with pytest.raises(PermissionError):
        await owner_dm(bot, 1, OWNER)


@pytest.mark.asyncio
async def test_dm_matching_history_only_returns_own_delivery():
    bot, dm = fixture_bot()
    assert await owner_dm(bot, 1, OWNER) is dm
    card = discord.Embed(title="模拟入场", description="AMD")
    dm.send = AsyncMock()

    async def history(**kwargs):
        yield SimpleNamespace(id=5, author=dm.recipients[0], embeds=[card])
        yield SimpleNamespace(id=6, author=dm.me, embeds=[card])

    dm.history = history
    assert (await deliver(dm, card)).id == 6
    dm.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_tick_books_share_only_one_poll_and_retry_unavailable_book():
    feed = AsyncMock(spec=FlowQuotes)
    feed.quotes.return_value = {}
    poll = PollQuotes(feed)
    assert await poll.quotes([BOOK.code], NOW) == {}
    assert await poll.select("AMD", "CALL", 100.7, NOW) is None
    feed.select.assert_not_awaited()
    feed.select.return_value = BOOK
    retry = NOW.replace(second=16)
    assert await poll.select("AMD", "CALL", 100.7, retry) == BOOK
    assert await poll.quotes([BOOK.code], retry) == {BOOK.code: BOOK}
    assert feed.select.await_count == feed.quotes.await_count == 1


@pytest_asyncio.fixture
async def desk(monkeypatch):
    db = Database("sqlite+aiosqlite:///:memory:")
    async with db.engine.begin() as conn:
        await conn.run_sync(GuildConfig.__table__.create)
        await conn.run_sync(FlowSession.__table__.create)
    bot, dm = fixture_bot()
    feed = AsyncMock(spec=FlowQuotes)
    feed.select.return_value = BOOK
    feed.bars.return_value = series()
    feed.quotes.return_value = {}
    messages = []

    def start(owner=OWNER):
        return flow.FlowCog(bot, db, IDS, feed, trend_owner_id=owner)

    async def persisted():
        async with db.session() as session:
            return (await session.get(FlowSession, (1, NOW.date()))).payload

    s = SimpleNamespace(
        dm=dm, bot=bot, feed=feed, db=db, start=start, messages=messages, read=persisted, fail=None
    )

    async def send(channel, card, *, image, existing, **kwargs):
        if channel is dm:
            assert "区间突破动量" in str(card.to_dict())
            if s.fail and s.fail in card.title:
                raise RuntimeError("blocked DM")
        else:
            assert "区间突破动量" not in str(card.to_dict()) and channel in flow.ROOMS
        mid = existing or len(messages) + 101
        messages.append((channel, card, mid, image))
        return SimpleNamespace(id=mid)

    monkeypatch.setattr(flow, "deliver", send)
    monkeypatch.setattr(flow, "private_room", lambda guild, ids, key: key)
    monkeypatch.setattr(flow, "render_flow_chart", lambda *args: b"chart")
    try:
        yield s
    finally:
        await db.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("both", [False, True])
async def test_trend_distinct_ledger_retry_close_and_restart(desk, both):
    d = desk
    d.feed.bars.return_value = series(both)
    await d.start().tick(NOW)
    await d.start().tick(NOW)
    payload = await d.read()
    assert len(payload["trades"]) == int(both)
    assert payload["rule"] == ACTIVE.key and payload["trend"]["rule"] == TREND.key
    assert len(payload["trend"]["trades"]) == 1
    assert payload["observed"] == payload["trend"]["observed"] == 1
    d.feed.select.assert_awaited_once()
    assert sum(c == "flow_stock_options" for c, *_ in d.messages) == int(both)
    [entry] = [m for m in d.messages if m[0] is d.dm]
    assert entry[3] == b"chart" and "卖一" in entry[1].description
    assert entry[2] == payload["trend"]["receipts"]["entry0"]
    end = NOW + 15 * MINUTE
    d.feed.bars.return_value = {}
    cog = d.start()
    await cog.tick(end.replace(second=22))
    assert cog.last is None
    pending = [m for m in d.messages if m[0] is d.dm][-1]
    assert "等待离场" in pending[1].title
    retry = end.replace(second=30)
    d.feed.quotes.return_value = {BOOK.code: replace(BOOK, timestamp=retry, bid=2.50, ask=2.55)}
    await cog.tick(retry)
    assert d.feed.quotes.await_count == 2
    closed = [m for m in d.messages if m[0] is d.dm][-1]
    assert closed[2] == pending[2] and "+48.00" in closed[1].description
    await cog.tick(CLOSE)
    await d.start().tick(CLOSE + MINUTE)
    payload = await d.read()
    assert payload["finished"] and payload["trend"]["finished"]
    [trend_summary] = [m for m in d.messages if m[0] is d.dm and "收盘" in m[1].title]
    [w1_summary] = [m for m in d.messages if m[0] == "flow_results"]
    assert trend_summary[2] == payload["trend"]["receipts"]["daily"]
    assert "+48.00" in trend_summary[1].description
    assert f"已计 {int(both)} 笔" in w1_summary[1].description
    assert w1_summary[2] == payload["receipts"]["daily"] != trend_summary[2]


@pytest.mark.asyncio
async def test_dm_summary_failure_retries_next_day_without_resending_w1(desk):
    d = desk
    d.feed.select.return_value = None
    await d.start().tick(NOW)
    d.fail = "收盘"
    with pytest.raises(RuntimeError, match="Incomplete"):
        await d.start().tick(CLOSE)
    payload = await d.read()
    assert payload["receipts"]["daily"] and not payload["trend"]["receipts"].get("daily")
    d.fail = None
    early = (NOW + timedelta(days=1)).replace(hour=7)
    await d.start().tick(early)
    await d.start().tick(early)
    assert len([m for m in d.messages if m[0] == "flow_results"]) == 1
    [report] = [m[1] for m in d.messages if m[0] is d.dm]
    assert "2026-12-15" in report.description and "已计 0 笔" in report.description
    assert "报价筛除 1 次" in report.fields[-1].value


@pytest.mark.asyncio
@pytest.mark.parametrize("recover", [True, False])
async def test_missed_entry_never_backposts_and_recovers_only_a_real_receipt(desk, recover):
    d = desk
    d.fail = "模拟入场"
    with pytest.raises(RuntimeError, match="Incomplete"):
        await d.start().tick(NOW)
    d.fail = None

    async def history(**kwargs):
        if recover:
            trade = (await d.read())["trend"]["trades"][0]
            yield SimpleNamespace(id=77, author=d.dm.me, embeds=[flow.trend_trade_card(trade)])

    d.dm.history = history
    await d.start().tick(NOW + MINUTE)
    await d.start().tick(CLOSE)
    payload = (await d.read())["trend"]
    assert (payload["receipts"].get("entry0") == 77) == recover
    dm = [m[1] for m in d.messages if m[0] is d.dm]
    assert len(dm) == 1 + int(recover)
    assert not any("模拟入场" in card.title for card in dm)
    assert f"未投递入场 {int(not recover)} 笔" in dm[-1].fields[-1].value


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", [None, 22])
async def test_disabled_mismatch_or_legacy_row_never_delivers_to_owners(desk, owner):
    d = desk
    await d.start(owner).tick(NOW)
    assert "trend" not in await d.read()
    await d.start().tick(CLOSE)
    assert not [m for m in d.messages if m[0] is d.dm]
    d.feed.select.assert_not_awaited()
    d.bot.create_dm.assert_not_awaited()


@pytest.mark.asyncio
async def test_error_in_trend_does_not_roll_back_w1(desk, monkeypatch):
    d = desk
    d.feed.bars.return_value = series(both=True)
    advance = flow.advance

    async def crash(state, *args, **kwargs):
        if kwargs.get("plan") == TREND:
            state["trades"].append({"bad": True})
            raise ValueError("injected")
        await advance(state, *args, **kwargs)

    monkeypatch.setattr(flow, "advance", crash)
    await d.start().tick(NOW)
    payload = await d.read()
    assert payload["receipts"]["entry0"]
    assert payload["trend"]["trades"] == [] and payload["trend"]["errors"] == 1
    assert not [m for m in d.messages if m[0] is d.dm]


def test_owner_alerts_are_opt_in_and_do_not_unlock_execution(monkeypatch, tmp_path):
    monkeypatch.setenv("DISCORD_GUILD_ID", "1")
    monkeypatch.setenv("DISCORD_OWNER_USER_ID", "3")
    monkeypatch.setenv("FEATURE_FLOW_SIMULATION_ENABLED", "true")
    monkeypatch.setenv("FEATURE_PERSONAL_EXECUTION_ENABLED", "false")
    monkeypatch.delenv("FEATURE_FLOW_TREND_OWNER_DM_ENABLED", raising=False)
    assert not Settings.load(tmp_path).flow_trend_owner_dm_enabled
    monkeypatch.setenv("FEATURE_FLOW_TREND_OWNER_DM_ENABLED", "true")
    config = Settings.load(tmp_path)
    assert config.flow_trend_owner_dm_enabled and not config.personal_execution_enabled
