"""Offline Discord fixtures for on-demand SPXW lookup."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from app.bot.flow_delivery import ROOMS, TRACKER
from app.bot.flow_spxw_lookup import SpxwLookup
from app.services.trading_calendar import ET

pytestmark = pytest.mark.asyncio
NOW = datetime(2026, 12, 16, 15, 10, 4, tzinfo=ET)
IDS = dict(
    guild_id=1, roles=dict(manager=2, bot=3), categories=dict(members=55), channels={TRACKER: 8}
)


def _message(content="spxw 699c", *, owner=False):
    channel = MagicMock(spec=discord.TextChannel, id=8)
    channel.name, channel.category_id, channel.overwrites = ROOMS[TRACKER], 55, {}
    guild = MagicMock(id=1, owner_id=11)
    roles = {k: MagicMock(id=k) for k in range(1, 5)}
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
    author = MagicMock(
        spec=discord.Member,
        id=11 if owner else 12,
        guild=guild,
        bot=False,
        system=False,
        roles=[] if owner else [roles[2]],
    )
    return SimpleNamespace(
        content=content,
        guild=guild,
        channel=channel,
        author=author,
        webhook_id=None,
        message_snapshots=[],
        reference=None,
        reply=AsyncMock(),
    )


@pytest.mark.parametrize("owner", [False, True])
async def test_exact_lookup_in_private_tracker(owner):
    feed = AsyncMock()
    feed.spxw_reference.return_value = dict(
        contract="SPXW 12/16 7000C",
        code="US.SPXW261216C7000000",
        spy_delta=0.45,
        delta=0.44,
        quote_at=NOW.isoformat(),
        bid=5.1,
        ask=5.2,
    )
    message = _message(owner=owner)
    await SpxwLookup()(message, IDS, feed, NOW.astimezone(UTC))
    feed.spxw_reference.assert_awaited_once_with("US.SPY261216C699000", NOW)
    message.reply.assert_awaited_once()
    options = message.reply.await_args.kwargs
    assert not options["mention_author"] and options["allowed_mentions"].to_dict() == {"parse": []}
    card = options["embed"]
    assert "SPY 12/16 699C" in card.title
    for text in ("SPXW 12/16 7000C", "0.45", "0.44", "$5.10", "$5.20", "15:10:04"):
        assert text in card.description
    assert "不下单" in card.footer.text


@pytest.mark.parametrize(
    "content,day,code",
    [
        ("SPXW   sPy  12/17   699.50 p ", NOW, "US.SPY261217P699500"),
        ("spxw 12/23 700.125C", NOW, "US.SPY261223C700125"),
        ("spxw 1/4 700C", NOW.replace(day=30), "US.SPY270104C700000"),
    ],
)
async def test_strict_contract_and_year_rollover(content, day, code):
    message = _message(content)
    feed = AsyncMock()
    feed.spxw_reference.return_value = None
    await SpxwLookup()(message, IDS, feed, day)
    feed.spxw_reference.assert_awaited_once_with(code, day)
    assert "暂无可靠匹配" in message.reply.await_args.kwargs["embed"].description


@pytest.mark.parametrize(
    "content",
    [
        "spxw",
        "spxw 0p",
        "spxw QQQ 699c",
        "spxw 699.0001c",
        "spxw 12/24 699c",
        "spxw 12/15 699p",
        "spxw 12/32 690C",
        "spxw 699c @someone",
    ],
)
async def test_help_rejects_invalid_and_out_of_window(content):
    message = _message(content)
    feed = AsyncMock()
    await SpxwLookup()(message, IDS, feed, NOW)
    feed.spxw_reference.assert_not_awaited()
    assert "spxw 699c" in message.reply.await_args.args[0]


@pytest.mark.parametrize(
    "case",
    [
        "noncommand",
        "dm",
        "guild",
        "channel",
        "webhook",
        "bot",
        "forward",
        "snapshot",
        "user",
        "nonmanager",
        "visible",
    ],
)
async def test_never_replies_or_requests_quotes_outside_private_human_command(case):
    message = _message()
    feed = AsyncMock()
    if case == "noncommand":
        message.content = "SPXW261216C7000000"
    elif case == "dm":
        message.guild = None
    elif case == "guild":
        message.guild.id = 12
    elif case == "channel":
        message.channel.id = 10
    elif case == "webhook":
        message.webhook_id = 44
    elif case == "bot":
        message.author.bot = True
    elif case == "forward":
        message.reference = SimpleNamespace(type=discord.MessageReferenceType.forward)
    elif case == "snapshot":
        message.message_snapshots = [object()]
    elif case == "user":
        message.author = MagicMock(spec=discord.User)
    elif case == "nonmanager":
        message.author.roles = []
    else:
        message.channel.permissions_for(message.guild.roles[-1]).view_channel = True
    await SpxwLookup()(message, IDS, feed, NOW)
    message.reply.assert_not_awaited()
    feed.spxw_reference.assert_not_awaited()


async def test_recheck_private_room_after_call():
    message = _message()
    feed = AsyncMock()

    async def expose(*args):
        message.channel.permissions_for(message.guild.roles[-1]).view_channel = True

    feed.spxw_reference.side_effect = expose
    await SpxwLookup()(message, IDS, feed, NOW)
    feed.spxw_reference.assert_awaited_once()
    message.reply.assert_not_awaited()


@pytest.mark.parametrize(
    "now",
    [
        NOW.replace(hour=9),
        NOW.replace(hour=16, minute=0, second=0),
        NOW.replace(day=25),
        NOW.replace(month=11, day=27, hour=13),
    ],
)
async def test_nonmarket_hours_full_and_short_sessions(now):
    message = _message()
    feed = AsyncMock()
    await SpxwLookup()(message, IDS, feed, now)
    feed.spxw_reference.assert_not_awaited()
    message.reply.assert_awaited_once()


async def test_cooldown_and_provider_failure_are_scoped_and_sanitized(caplog):
    message = _message()
    feed = AsyncMock()
    feed.spxw_reference.side_effect = RuntimeError("private diagnostic")
    lookup = SpxwLookup()
    await lookup(message, IDS, feed, NOW)
    await lookup(message, IDS, feed, NOW + timedelta(seconds=4))
    feed.spxw_reference.assert_awaited_once()
    card = message.reply.await_args.kwargs["embed"]
    assert "暂无可靠匹配" in card.description
    assert "private diagnostic" not in caplog.text + str(card.to_dict())
    await lookup(_message(owner=True), IDS, feed, NOW + timedelta(seconds=4))
    await lookup(message, IDS, feed, NOW + timedelta(seconds=5))
    assert feed.spxw_reference.await_count == 3
