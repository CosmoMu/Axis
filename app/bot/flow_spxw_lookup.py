"""On-demand, read-only SPY to SPXW comparison in the private FLOW tracker."""

from __future__ import annotations

import asyncio
import logging
import re
from contextlib import suppress
from datetime import date, datetime, timedelta
from decimal import Decimal

import discord

from app.bot.flow_delivery import TRACKER, private_room, spxw_line
from app.integrations.flow_quotes import FlowQuotes
from app.integrations.massive_market_data import massive_option_ticker
from app.integrations.moomoo_market_data import moomoo_option_code
from app.services.trading_calendar import ET, TradingCalendarService

log = logging.getLogger(__name__)
_QUERY = re.compile(
    r"(?:SPY\s+)?(?:(\d{1,2})/(\d{1,2})\s+)?([1-9]\d{0,4}(?:\.\d{1,3})?)\s*([CP])",
    re.ASCII | re.IGNORECASE,
)
_HELP = (
    "查询 SPY 对应的 SPXW\n"
    "当日到期 `spxw 699c` 或 `spxw 699p`\n"
    "指定日期 `spxw 12/17 699c`（美东今天至未来 7 天）\n"
    "仅限美股正常交易时段，每人 5 秒可查一次。"
)


def _contract(query: str, today: date) -> tuple[date, str, str] | None:
    match = _QUERY.fullmatch(query)
    if not match:
        return None
    month, day, price, letter = match.groups()
    strike, side = Decimal(price), letter.upper()
    for offset in range(8):
        expiry = today + timedelta(days=offset)
        if month and (expiry.month, expiry.day) != (int(month), int(day)):
            continue
        option = massive_option_ticker("SPY", expiry, strike, "CALL" if side == "C" else "PUT")
        label = f"SPY {expiry:%m/%d} {strike.normalize():f}{side}"
        return expiry, moomoo_option_code(option), label
    return None


def _authorized(message: discord.Message, ids: dict) -> bool:
    guild, author = message.guild, message.author
    if (
        guild is None
        or guild.id != ids.get("guild_id")
        or message.channel.id != ids.get("channels", {}).get(TRACKER)
        or not isinstance(author, discord.Member)
        or author.guild.id != guild.id
        or author.bot
        or author.system
        or message.webhook_id is not None
        or message.message_snapshots
        or (message.reference and message.reference.type == discord.MessageReferenceType.forward)
        or (
            author.id != guild.owner_id
            and not any(role.id == ids.get("roles", {}).get("manager") for role in author.roles)
        )
    ):
        return False
    try:
        return private_room(guild, ids, TRACKER).id == message.channel.id
    except (AttributeError, KeyError, PermissionError, ValueError):
        return False


class SpxwLookup:
    def __init__(self) -> None:
        self._calendar = TradingCalendarService()
        self._next: dict[int, datetime] = {}

    async def __call__(
        self, message: discord.Message, ids: dict, feed: FlowQuotes, now: datetime
    ) -> None:
        words = message.content.strip().split(maxsplit=1)
        if not words or words[0].lower() != "spxw" or not _authorized(message, ids):
            return
        now = now.astimezone(ET)
        user = message.author.id
        if self._next.get(user, now) > now:
            return
        parsed = _contract(words[1], now.date()) if len(words) == 2 else None
        text, card = _HELP, None
        if parsed:
            expiry, code, label = parsed
            if not self._calendar.is_trading_day(expiry):
                text = f"{expiry:%m/%d} 美股休市，请指定交易日。"
            elif not self._calendar.is_market_open(now) or now >= self._calendar.session_close(
                now.date()
            ):
                text = "当前不在美股正常交易时段，暂不提供实时 SPXW 对照。"
            else:
                self._next[user] = now + timedelta(seconds=5)
                try:
                    async with asyncio.timeout(3):
                        result = await feed.spxw_reference(code, now)
                except Exception as exc:
                    log.warning("event=flow_spxw_lookup_failed error_type=%s", type(exc).__name__)
                    result = None
                line = spxw_line({"symbol": "SPY", "code": code, "spxw": result})
                text = None
                card = discord.Embed(
                    title=f"{label} · 同到期、同方向 Delta 对照",
                    description=line,
                    colour=0x70D5B6 if result else 0x8994A2,
                )
                card.set_footer(text="AXIS · 成本和风险不同，仓位不可照搬 · 不下单")
        if _authorized(message, ids):
            with suppress(discord.HTTPException):
                await message.reply(
                    text,
                    embed=card,
                    mention_author=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
