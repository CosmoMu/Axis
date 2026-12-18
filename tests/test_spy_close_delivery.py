from datetime import date, datetime, time
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from app.bot.spy_close_delivery import TITLE_PREFIX, bump, is_board, upsert
from app.services.trading_calendar import ET

DAY = date(2026, 12, 18)
TITLE = TITLE_PREFIX + DAY.isoformat()
BOT = 123


def message(mid, title=TITLE, *, author=BOT, webhook=None):
    return SimpleNamespace(
        id=mid,
        webhook_id=webhook,
        author=SimpleNamespace(id=author),
        embeds=[discord.Embed(title=title)] if title else [],
        attachments=[],
        edit=AsyncMock(),
        delete=AsyncMock(),
    )


def room(*newest_first):
    async def history(*, after, oldest_first, limit):
        assert after == datetime.combine(DAY, time(9, 30), tzinfo=ET)
        assert not oldest_first and limit is None
        for msg in newest_first:
            yield msg

    return SimpleNamespace(
        guild=SimpleNamespace(me=SimpleNamespace(id=BOT)),
        history=history,
        send=AsyncMock(return_value=message(100)),
    )


def test_strict_title_and_sender_identity():
    assert is_board(message(1), BOT)
    assert not is_board(message(2, author=42), BOT)
    assert not is_board(message(3, webhook=16), BOT)
    for title in (None, TITLE + "复盘", TITLE_PREFIX + "20261218", TITLE_PREFIX + "2026-02-30"):
        assert not is_board(message(4, title), BOT)


@pytest.mark.asyncio
@pytest.mark.parametrize("image", [None, b"fresh"])
async def test_latest_edits_in_place_and_reconciles_old_duplicates(image):
    latest, previous = message(2), message(1)
    channel = room(latest, previous)
    card = discord.Embed(title=TITLE).set_image(url="https://invalid.example/stale")
    assert await upsert(channel, card, image) == 2
    channel.send.assert_not_awaited()
    latest.delete.assert_not_awaited()
    previous.delete.assert_awaited_once()
    options = latest.edit.await_args.kwargs
    assert options["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()
    if image:
        (file,) = options["attachments"]
        assert file.fp.read() == image
        assert options["embed"].image.url == f"attachment://{file.filename}"
    else:
        assert options["attachments"] == [] and not options["embed"].image.url


@pytest.mark.asyncio
async def test_new_message_above_board_reposts_first_and_only_removes_own_same_day():
    old = message(1)
    keep = [
        message(60, webhook=9),
        message(59, author=42),
        message(58, TITLE_PREFIX + "2026-12-17"),
        *(message(i, "其他消息") for i in range(57, 1, -1)),
    ]
    channel = room(*keep, old)
    channel.send.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        await upsert(channel, discord.Embed(title=TITLE), None)
    old.delete.assert_not_awaited()
    channel.send.side_effect = None
    assert await upsert(channel, discord.Embed(title=TITLE), None) == 100
    old.delete.assert_awaited_once()
    assert channel.send.await_args.kwargs["silent"]
    for other in keep:
        other.edit.assert_not_awaited()
        other.delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_bump_preserves_quote_time_and_reuploads_chart_before_deletion():
    old = message(1)
    stamp = datetime.combine(DAY, time(15, 10), tzinfo=ET)
    old.embeds[0].timestamp = stamp
    old.embeds[0].description = "预估 $720"
    old.embeds[0].set_image(url="https://cdn.example/old")
    file = discord.File(BytesIO(b"chart"), "gex.png")
    old.attachments = [SimpleNamespace(to_file=AsyncMock(return_value=file))]
    channel = room(message(2, "盘中确认"), old)
    assert await bump(channel, DAY) == 100
    options = channel.send.await_args.kwargs
    assert options["silent"] and options["file"] is file
    assert options["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()
    card = options["embed"]
    assert card.timestamp == stamp and card.description == "预估 $720"
    assert card.image.url == "attachment://gex.png"
    assert old.embeds[0].image.url == "https://cdn.example/old"
    old.delete.assert_awaited_once()


@pytest.mark.asyncio
async def test_bump_does_not_loop_resurrect_or_break_missing_images():
    old = message(1)
    other = message(2, None)
    old.embeds[0].set_image(url="https://cdn.example/old")
    for channel in (room(old), room(other), room(other, old), room()):
        assert await bump(channel, DAY) is None
        channel.send.assert_not_awaited()
    old.delete.assert_not_awaited()
    other.delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_text_only_bump_survives_concurrent_disappearance_of_old_card():
    old = message(1)
    old.embeds[0].description = "行情不完整或已过时"
    old.delete.side_effect = discord.NotFound(SimpleNamespace(status=404, reason="gone"), "gone")
    channel = room(message(2, None), old)
    assert await bump(channel, DAY) == 100
    options = channel.send.await_args.kwargs
    assert options["embed"].to_dict() == old.embeds[0].to_dict()
    assert "file" not in options


@pytest.mark.asyncio
async def test_unknown_card_title_cannot_modify_messages():
    channel = room(message(1))
    with pytest.raises(ValueError):
        await upsert(channel, discord.Embed(title="盘中确认"), None)
    channel.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_discord_embed_without_attachments_reuses_only_same_room_png():
    old = message(1)
    channel = room(message(2, "盘中确认"), old)
    channel.id = 22
    data = b"\x89PNG\r\n\x1a\nimage"
    get = AsyncMock(return_value=data)
    channel._state = SimpleNamespace(http=SimpleNamespace(get_from_cdn=get))
    for path in ("23/9/spy-close.png", "22/9/other.png"):
        old.embeds[0].set_image(url=f"https://cdn.discordapp.com/attachments/{path}")
        assert await bump(channel, DAY) is None
    get.assert_not_awaited()
    url = "https://cdn.discordapp.com/attachments/22/9/spy-close.png?test"
    old.embeds[0].set_image(url=url)
    assert await bump(channel, DAY) == 100
    get.assert_awaited_once_with(url)
    options = channel.send.await_args.kwargs
    assert options["file"].fp.read() == data
    assert options["embed"].image.url == "attachment://spy-close.png"
    old.delete.assert_awaited_once()


@pytest.mark.asyncio
async def test_settlement_edits_only_existing_current_day_card_without_duplicate_notes():
    from app.bot.spy_close_delivery import annotate

    old = message(1)
    old.embeds[0].description = "预估 $720"
    channel = room(old)
    await annotate(channel, DAY, "收盘 $721")
    old.edit.assert_awaited_once()
    card = old.edit.await_args.kwargs["embed"]
    assert card.fields[0].value == "收盘 $721" and card.description == "预估 $720"
    old.embeds[0] = card
    await annotate(channel, DAY, "重复")
    other = room(message(99, TITLE_PREFIX + "2026-12-17"))
    await annotate(other, DAY, "旧记录")
    other.send.assert_not_called()
    old.edit.assert_awaited_once()
    channel.send.assert_not_called()
