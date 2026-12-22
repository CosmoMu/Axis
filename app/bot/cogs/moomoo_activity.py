from __future__ import annotations

import asyncio
import logging
import time
from contextlib import suppress
from datetime import UTC, datetime

import discord
from discord.ext import commands, tasks

from app.bot.cogs.system_alerts import report_system_failure, report_system_recovery
from app.bot.flow_delivery import private_channel
from app.bot.moomoo_activity_cards import activity_event_embed, daily_summary_embeds
from app.bot.position_watch import PositionWatch
from app.services.daily_summary import scheduled_session_date
from app.services.moomoo_activity import MoomooActivityEvent, MoomooActivityService
from app.services.trading_calendar import TradingCalendarService

logger = logging.getLogger(__name__)


class MoomooActivityCog(commands.Cog):
    def __init__(
        self,
        bot: commands.Bot,
        *,
        service: MoomooActivityService,
        discord_ids: dict,
        guild_id: int,
        owner_id: int | None,
        reconcile_seconds: int,
        summary_hhmm: str,
        watch: PositionWatch | None = None,
    ) -> None:
        self.bot = bot
        self.service = service
        self.guild_id = guild_id
        self.discord_ids = discord_ids
        self.owner_id = owner_id
        self.summary_hhmm = summary_hhmm
        self.watch = watch
        self.reconcile_seconds = reconcile_seconds
        self.calendar = TradingCalendarService()
        self._failure_active = False
        self._last_reconcile_attempt = 0.0
        self._last_summary_attempt = 0.0
        self._check_recovery = True
        self.reconcile_loop.change_interval(seconds=reconcile_seconds)
        self.reconcile_loop.start()
        self.summary_loop.start()

    def cog_unload(self) -> None:
        self.reconcile_loop.cancel()
        self.summary_loop.cancel()
        if self.watch:
            self.watch.cancel()

    @tasks.loop(seconds=15)
    async def reconcile_loop(self) -> None:
        now = time.monotonic()
        if now - self._last_reconcile_attempt < max(1.0, self.reconcile_seconds * 0.8):
            return
        self._last_reconcile_attempt = now
        try:
            snapshot = await asyncio.wait_for(
                self.service.reconcile(),
                timeout=max(20, self.reconcile_seconds * 2),
            )
            if self.watch:
                self.watch.schedule(self.bot, snapshot, self.calendar)
            await asyncio.wait_for(self._dispatch_pending(), timeout=45)
            if self._failure_active or self._check_recovery:
                with suppress(Exception):
                    await asyncio.wait_for(
                        report_system_recovery(
                            self.bot,
                            service="Moomoo Real Account Mirror",
                            error_type="MOOMOO_ACTIVITY_MIRROR_FAILED",
                            affected="Real account read-only synchronization",
                        ),
                        timeout=15,
                    )
                    self._check_recovery = False
                self._failure_active = False
        except Exception as exc:
            code = str(getattr(exc, "code", type(exc).__name__))[:200]
            logger.warning("event=moomoo_activity_reconcile_failed code=%s", code)
            if not self._failure_active:
                with suppress(Exception):
                    await asyncio.wait_for(
                        report_system_failure(
                            self.bot,
                            severity="ERROR",
                            service="Moomoo Real Account Mirror",
                            error_type="MOOMOO_ACTIVITY_MIRROR_FAILED",
                            affected="Real account read-only synchronization",
                            detail=code,
                        ),
                        timeout=15,
                    )
            self._failure_active = True

    @reconcile_loop.before_loop
    async def before_reconcile_loop(self) -> None:
        await self.bot.wait_until_ready()

    @tasks.loop(seconds=60)
    async def summary_loop(self) -> None:
        now = time.monotonic()
        if now - self._last_summary_attempt < 55:
            return
        self._last_summary_attempt = now
        session_date = scheduled_session_date(datetime.now(UTC), self.summary_hhmm)
        if session_date is None or not self.calendar.is_trading_day(session_date):
            return
        try:
            claim = await self.service.prepare_daily_summary(session_date)
            if claim is None:
                return
            message_ids = []
            for embed in daily_summary_embeds(claim.snapshot):
                message = await self._channel().send(
                    embed=embed,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                message_ids.append(message.id)
            await self.service.mark_summary_published(claim.id, message_ids)
            with suppress(Exception):
                await report_system_recovery(
                    self.bot,
                    service="Moomoo Real Account Mirror",
                    error_type="MOOMOO_ACTIVITY_SUMMARY_FAILED",
                    affected="Real account close summary",
                )
        except Exception as exc:
            logger.warning(
                "event=moomoo_activity_summary_failed error_type=%s", type(exc).__name__
            )
            await report_system_failure(
                self.bot,
                severity="ERROR",
                service="Moomoo Real Account Mirror",
                error_type="MOOMOO_ACTIVITY_SUMMARY_FAILED",
                affected="Real account close summary",
                detail=str(getattr(exc, "code", type(exc).__name__))[:200],
            )

    @summary_loop.before_loop
    async def before_summary_loop(self) -> None:
        await self.bot.wait_until_ready()

    def _channel(self) -> discord.TextChannel:
        guild = self.bot.get_guild(self.guild_id)
        if guild is None or not self.owner_id or guild.owner_id != self.owner_id:
            raise PermissionError("Account mirror owner unavailable")
        return private_channel(
            guild, self.discord_ids, "one_k_challenge", "💰・真实账户记录", require_files=False
        )

    async def _dispatch_pending(self) -> None:
        for event in await self.service.pending_events():
            embed = activity_event_embed(event)
            message = await self._find_existing_event(self._channel(), embed, event)
            if message is None:
                channel = self._channel()
                message = await asyncio.wait_for(
                    channel.send(
                        embed=embed,
                        allowed_mentions=discord.AllowedMentions.none(),
                        nonce=event.delivery_key,
                    ),
                    timeout=20,
                )
            # A retry of the first send may recover an earlier partial via Discord's nonce.
            # Recheck visibility after every network wait, including before editing a receipt.
            channel = self._channel()
            nonce = getattr(message, "nonce", None)
            if (
                message.author.id != self.bot.user.id
                or message.channel.id != channel.id
                or (nonce is not None and event.delivery_key and str(nonce) != event.delivery_key)
            ):
                raise PermissionError("Unexpected account mirror receipt")
            if message.embeds != [embed]:
                await asyncio.wait_for(
                    message.edit(embed=embed, allowed_mentions=discord.AllowedMentions.none()),
                    timeout=20,
                )
            await asyncio.wait_for(
                self.service.mark_notified(event, message_id=message.id), timeout=20
            )

    async def _find_existing_event(
        self,
        channel: discord.abc.Messageable,
        embed: discord.Embed,
        event: MoomooActivityEvent | None = None,
    ) -> discord.Message | None:
        if event and event.message_id:
            try:
                return await channel.fetch_message(event.message_id)
            except discord.NotFound:
                # The original was removed. Only a newly arrived fill can trigger this path.
                return None
        history = getattr(channel, "history", None)
        if history is None:
            return None
        bot_user = self.bot.user
        async for message in history(limit=100):
            if bot_user is None or message.author.id != bot_user.id:
                continue
            if event and event.delivery_key:
                if str(getattr(message, "nonce", None)) == event.delivery_key:
                    return message
                continue
            for candidate in message.embeds:
                if candidate.timestamp is not None and candidate == embed:
                    return message
        return None
