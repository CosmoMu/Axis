"""Maintain a single, silent SPY close board at the end of the market room."""

from __future__ import annotations

import logging
import re
from datetime import date, datetime, time
from io import BytesIO
from urllib.parse import urlsplit

import discord

from app.services.trading_calendar import ET

TITLE_PREFIX = "SPY · 收盘估计与 0DTE GEX · "
_FILENAME = "spy-close.png"
logger = logging.getLogger(__name__)


def _day(title: str | None) -> date | None:
    if not title or not title.startswith(TITLE_PREFIX):
        return None
    try:
        day = date.fromisoformat(title[len(TITLE_PREFIX) :])
    except ValueError:
        return None
    return day if title == TITLE_PREFIX + day.isoformat() else None


def is_board(message: discord.Message, bot_id: int) -> bool:
    return (
        message.author.id == bot_id
        and message.webhook_id is None
        and len(message.embeds) == 1
        and _day(message.embeds[0].title) is not None
    )


async def _history(channel: discord.TextChannel, day: date) -> tuple[bool, list[discord.Message]]:
    me = channel.guild.me
    if me is None:
        raise PermissionError("Missing guild bot identity")
    opened = datetime.combine(day, time(9, 30), tzinfo=ET)
    title = TITLE_PREFIX + day.isoformat()
    latest = None
    boards = []
    # With an 'after' bound discord.py defaults to oldest first.
    async for msg in channel.history(after=opened, oldest_first=False, limit=None):
        if latest is None:
            latest = msg.id
        if is_board(msg, me.id) and msg.embeds[0].title == title:
            boards.append(msg)
    return bool(boards and boards[0].id == latest), boards


async def _replace(
    channel: discord.TextChannel,
    card: discord.Embed,
    file: discord.File | None,
    boards: list[discord.Message],
    *,
    edit: bool,
) -> int:
    mentions = discord.AllowedMentions.none()
    if edit:
        current, *boards = boards
        await current.edit(
            embed=card, attachments=[file] if file else [], allowed_mentions=mentions
        )
    else:
        options = {"file": file} if file else {}
        current = await channel.send(embed=card, silent=True, allowed_mentions=mentions, **options)
    # Only prune verified copies after acknowledgement. Reconcile interrupted cleanup next slot.
    for old in boards:
        try:
            await old.delete()
        except discord.NotFound:
            pass
        except discord.HTTPException as exc:
            logger.warning("event=spy_close_cleanup_failed status=%s", exc.status)
    return current.id


async def upsert(channel: discord.TextChannel, card: discord.Embed, image: bytes | None) -> int:
    day = _day(card.title)
    if day is None:
        raise ValueError("Invalid SPY close board title")
    latest, boards = await _history(channel, day)
    file = discord.File(BytesIO(image), _FILENAME) if image else None
    card = card.copy().set_image(url=f"attachment://{_FILENAME}" if file else None)
    return await _replace(channel, card, file, boards, edit=latest)


async def bump(channel: discord.TextChannel, day: date) -> int | None:
    """Move today's existing board without changing its data or quote timestamp."""
    latest, boards = await _history(channel, day)
    if latest or not boards:
        return None
    old = boards[0]
    card = old.embeds[0].copy()
    file = None
    if old.attachments:
        file = await old.attachments[0].to_file()
        # Discord resolves attachment:// to a CDN URL tied to the *old* message.
        card.set_image(url=f"attachment://{file.filename}")
    elif card.image.url:
        # Discord frequently omits embed-only uploads from Message.attachments.
        # Only copy our PNG from this room, never re-use a link to a deleted message.
        url = urlsplit(card.image.url)
        if (
            url.scheme != "https"
            or url.netloc != "cdn.discordapp.com"
            or not re.fullmatch(
                rf"/attachments/{channel.id}/[0-9]+/{re.escape(_FILENAME)}", url.path
            )
        ):
            return None
        data = await channel._state.http.get_from_cdn(card.image.url)
        if not data.startswith(b"\x89PNG\r\n\x1a\n"):
            return None
        file = discord.File(BytesIO(data), _FILENAME)
        card.set_image(url=f"attachment://{_FILENAME}")
    return await _replace(channel, card, file, boards, edit=False)


async def annotate(channel: discord.TextChannel, day: date, summary: str) -> None:
    """Append actuals once to the existing card only, never recreate deleted history."""
    _, boards = await _history(channel, day)
    if not boards:
        return
    message = boards[0]
    card = message.embeds[0].copy()
    name = "收盘核对"
    if any(field.name == name for field in card.fields):
        return
    card.add_field(name=name, value=summary, inline=False)
    await message.edit(embed=card, allowed_mentions=discord.AllowedMentions.none())
