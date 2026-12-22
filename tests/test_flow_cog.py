from dataclasses import replace
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from app.bot.cogs import flow
from app.bot.cogs.moomoo_activity import MoomooActivityCog
from app.bot.cogs.research import research_authorization_error
from app.bot.flow_delivery import ROOMS, private_channel, private_room
from app.db.models import FlowSession, GuildConfig
from app.db.session import Database
from app.integrations.flow_quotes import SYMBOLS, OptionQuote
from app.services.flow_strategy import Bar
from app.services.trading_calendar import ET


def test_research_room_is_private_and_existing_lounge_unchanged():
    base = dict(
        guild_id=1,
        expected_guild_id=1,
        user_id=10,
        owner_user_id=11,
        card_testing_channel_id=2,
        member_lounge_channel_id=3,
        private_research_channel_id=4,
        mode="MEMBER_LOUNGE",
        has_lounge_access=True,
    )
    assert research_authorization_error(channel_id=3, **base) is None
    assert research_authorization_error(channel_id=4, **base) == "PERMISSION_DENIED"
    assert research_authorization_error(channel_id=4, is_manager=True, **base) is None
    assert research_authorization_error(channel_id=4, **{**base, "user_id": 11}) is None
    assert research_authorization_error(channel_id=4, is_manager=True, **{**base, "guild_id": 2})


@pytest.mark.asyncio
async def test_real_account_records_allow_only_owner_and_verified_bot(monkeypatch):
    guild = MagicMock(id=1, owner_id=10)
    guild.me.id = 20
    manager = MagicMock(id=2)
    bot_role = MagicMock(id=3)
    bot_role.tags.bot_id = guild.me.id
    guild.roles = [manager, bot_role, MagicMock(id=4)]
    guild.me.roles = [bot_role]
    guild.get_role.side_effect = {r.id: r for r in guild.roles}.get
    channel = MagicMock(spec=discord.TextChannel)
    channel.name = "💰・真实账户记录"
    channel.category_id = 55
    guild.get_channel.return_value = channel
    channel.overwrites = {
        MagicMock(id=10): discord.PermissionOverwrite(view_channel=True),
        bot_role: discord.PermissionOverwrite(view_channel=True),
        manager: discord.PermissionOverwrite(view_channel=False),
    }
    flags = {r: discord.Permissions.none() for r in guild.roles}
    flags[guild.me] = discord.Permissions(
        view_channel=True, send_messages=True, read_message_history=True, embed_links=True
    )
    flags[bot_role] = flags[guild.me]
    channel.permissions_for.side_effect = flags.get
    cog = object.__new__(MoomooActivityCog)
    cog.bot = MagicMock()
    cog.bot.get_guild.return_value = guild
    cog.guild_id, cog.owner_id = 1, 10
    cog.discord_ids = dict(
        guild_id=1, roles=dict(manager=2, bot=3), categories=dict(members=55),
        channels=dict(one_k_challenge=8),
    )
    assert cog._channel() is channel
    for actor in (manager, guild.roles[-1]):
        flags[actor] = discord.Permissions.all()
        with pytest.raises(PermissionError):
            cog._channel()
        flags[actor] = discord.Permissions.none()
    guild.owner_id = 11
    with pytest.raises(PermissionError):
        cog._channel()
    guild.owner_id = 10
    bot_role.tags.bot_id = 21
    with pytest.raises(PermissionError):
        cog._channel()
    bot_role.tags.bot_id = guild.me.id

    # An access change while looking for a duplicate receipt must block the send.
    async def change_access(*args):
        channel.overwrites[MagicMock(id=9)] = discord.PermissionOverwrite(view_channel=True)

    cog._find_existing_event = change_access
    cog.service = AsyncMock()
    cog.service.pending_events.return_value = [object()]
    monkeypatch.setattr("app.bot.cogs.moomoo_activity.activity_event_embed", lambda e: e)
    with pytest.raises(PermissionError):
        await cog._dispatch_pending()
    channel.send.assert_not_called()
    cog.service.mark_notified.assert_not_awaited()


def test_no_delivery_when_role_or_member_gains_visibility():
    channel = MagicMock(spec=discord.TextChannel)
    channel.name = ROOMS["flow_market"]
    channel.category_id = 55
    channel.overwrites = {}
    guild = MagicMock(id=1)
    roles = {k: MagicMock(id=k) for k in [1, 2, 3, 4]}
    guild.roles = list(roles.values())
    guild.get_role.side_effect = roles.get
    guild.get_channel.return_value = channel
    guild.me.roles = [roles[3]]
    flags = {
        role: discord.Permissions.all() if k in (2, 3) else discord.Permissions.none()
        for k, role in roles.items()
    }
    flags[guild.me] = discord.Permissions.all()
    channel.permissions_for.side_effect = flags.get
    ids = dict(
        guild_id=1,
        roles=dict(manager=2, bot=3),
        categories=dict(members=55),
        channels=dict(flow_market=8),
    )
    assert private_room(guild, ids, "flow_market") == channel
    flags[guild.me].attach_files = False
    with pytest.raises(PermissionError):
        private_room(guild, ids, "flow_market")
    assert private_channel(guild, ids, "flow_market", channel.name, require_files=False) == channel
    flags[guild.me].embed_links = False
    with pytest.raises(PermissionError):
        private_channel(guild, ids, "flow_market", channel.name, require_files=False)
    flags[guild.me].embed_links = True
    flags[guild.me].attach_files = True
    flags[roles[4]].view_channel = True
    with pytest.raises(PermissionError):
        private_room(guild, ids, "flow_market")
    flags[roles[4]].view_channel = False
    channel.overwrites = {MagicMock(id=11): discord.PermissionOverwrite(view_channel=True)}
    with pytest.raises(PermissionError):
        private_room(guild, ids, "flow_market")
    with pytest.raises(ValueError):
        private_room(guild, ids, "flow_futures")


@pytest.mark.asyncio
@pytest.mark.parametrize("proxy", [False, True])
async def test_sqlite_restart_same_signal_single_dashboard_and_close(monkeypatch, proxy):
    db = Database("sqlite+aiosqlite:///:memory:")
    async with db.engine.begin() as conn:
        await conn.run_sync(GuildConfig.__table__.create)
        await conn.run_sync(FlowSession.__table__.create)
    now = datetime(2026, 12, 11, 10, 40, 8, tzinfo=ET)
    end = now.replace(second=0)
    minute = timedelta(minutes=1)
    before = [Bar(end - i * minute, 100, 100.3, 99.7, 100, 1000) for i in range(69, 0, -1)]
    bars = {s: before + [Bar(end, 100, 100.3, 99.7, 100, 1000)] for s in SYMBOLS}
    symbol = "QQQ" if proxy else "SPY"
    # Reach the 85-point direct-entry threshold before validating the option spread.
    bars[symbol][-61] = replace(bars[symbol][-61], open=99.99)
    bars[symbol][-1] = Bar(end, 100, 100.8, 99.9, 100.6, 1500)
    feed = AsyncMock()
    feed.bars.return_value = bars
    code = f"US.{symbol}261218C101000"
    initial = OptionQuote(
        code, 1.50 if proxy else 1.95, 2, now, symbol, date(2026, 12, 18), 101, "CALL"
    )
    feed.quotes.return_value = {code: initial}
    exit_quotes = {
        code: OptionQuote(code, 2.5, 2.55, now + minute, "SPY", date(2026, 12, 18), 101, "CALL")
    }
    bot = MagicMock()
    bot.get_guild.return_value = SimpleNamespace(id=1)
    posts = []

    async def publish(channel, card, image, existing, **kwargs):
        posts.append((channel, card, image, existing))
        return SimpleNamespace(id=existing or len(posts))

    monkeypatch.setattr(flow, "private_room", lambda guild, ids, key: key)
    monkeypatch.setattr(flow, "deliver", publish)

    def restart():
        return flow.FlowCog(bot, db, dict(guild_id=1), feed)

    try:
        await restart().tick(now)
        if proxy:
            assert all(not m[1].title.startswith("入场") for m in posts)
            async with db.session() as session:
                payload = (await session.get(FlowSession, (1, now.date()))).payload
            assert payload["trades"] == [] and payload["skipped"] == 1
            return
        assert len(posts) == 4
        assert posts[0][1].title.startswith("入场 · ")
        assert posts[0][1].fields[0].name == "开盘首破"
        assert posts[1][0] == flow.TRACKER and "跟踪中 **1**" in posts[1][1].description
        assert "15 分钟后复核" in posts[1][1].fields[0].name
        assert posts[0][0] == flow.TRACKER and posts[0][2].startswith(b"\x89PNG")
        await restart().tick(now)
        assert len(posts) == 4
        feed.quotes.return_value = exit_quotes
        for series in bars.values():
            series.append(Bar(end + minute, 100, 110, 100, 110, 1000))
        cog = restart()
        await cog.tick(now + minute)
        assert len(posts) == 7 and posts[-1][0] == "flow_radar" and posts[-1][-1]
        assert "离场 · " in posts[-3][1].title
        assert posts[-2][0] == flow.TRACKER and posts[-2][-1] == 2
        await cog.tick(now.replace(hour=16))
        await restart().tick(now.replace(hour=17))
        assert len(posts) == 9 and posts[-1][0] == flow.TRACKER
        assert posts[-2][0] == flow.TRACKER and "今日跟踪结束" in posts[-2][1].description
        async with db.session() as session:
            payload = (await session.get(FlowSession, (1, now.date()))).payload
        assert "shadow" not in payload
        assert len(payload["trades"]) == 1 and "net" not in payload["trades"][0]
        assert "+25.00%" in posts[-1][1].fields[0].value
        assert "100.0%" in posts[-1][1].description
        assert feed.quotes.await_count == 3
        await restart().tick(now + timedelta(days=1))
        assert len(posts) == 9 and feed.bars.await_count == 3
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_real_feed_roster_fallback_retry_persistence_restart_and_day_rollover():
    import asyncio

    from app.services.flow_universe import ACTIVE_SYMBOLS, live_symbols

    db = Database("sqlite+aiosqlite:///:memory:")
    async with db.engine.begin() as conn:
        await conn.run_sync(GuildConfig.__table__.create)
        await conn.run_sync(FlowSession.__table__.create)
    now = datetime(2026, 12, 17, 10, 12, 21, tzinfo=ET)
    names = (
        "MRNA",
        "AVGO",
        "ORCL",
        "INTC",
        "TSM",
        "BE",
        "MSTR",
        "ARM",
        "NBIS",
        "PLTR",
        "WDC",
        "COHR",
        "SOFI",
        "NFLX",
        "CRWV",
    )
    read = []

    async def bars(_):
        read.append(await asyncio.to_thread(live_symbols))
        return {}

    feed = flow.FlowQuotes("", 0, sdk=True)
    feed.hot_stocks = AsyncMock(side_effect=[(), names, ("MRNA", "AVGO")])
    feed.bars = bars
    feed.sample_shadow = AsyncMock()

    def build():
        cog = flow.FlowCog(MagicMock(), db, dict(guild_id=7), feed)
        cog.publish = AsyncMock()
        return cog

    try:
        cog = build()
        for delta in (0, 1, 5):
            await cog.tick(now + timedelta(minutes=delta))
        assert read == [ACTIVE_SYMBOLS, ACTIVE_SYMBOLS, (*ACTIVE_SYMBOLS, *names)]
        assert feed.hot_stocks.await_count == 2
        async with db.session() as session:
            saved = (await session.get(FlowSession, (7, now.date()))).payload
            assert saved["hot_list"]["symbols"] == list(names)
        assert live_symbols() == ACTIVE_SYMBOLS
        other = build()
        await other.tick(now + timedelta(minutes=6))
        assert read[-1] == (*ACTIVE_SYMBOLS, *names)
        assert feed.hot_stocks.await_count == 2
        await other.tick(now + timedelta(days=1))
        assert read[-1] == (*ACTIVE_SYMBOLS, "MRNA", "AVGO")
        assert feed.hot_stocks.await_count == 3
    finally:
        await db.dispose()
