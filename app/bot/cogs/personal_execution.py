from __future__ import annotations

import asyncio
import logging
from datetime import time
from time import monotonic
from zoneinfo import ZoneInfo

import discord
from discord.ext import commands, tasks

from app.bot.flow_delivery import private_channel
from app.bot.personal_execution_cards import (
    LEGACY_TITLE,
    PANEL_TITLE,
    event_embed,
    personal_control_embed,
)
from app.bot.views.personal_execution_views import PersonalExecutionControlView
from app.db.models import GuildConfig
from app.integrations.moomoo_personal_execution import PersonalBrokerError
from app.services.personal_execution import PersonalExecutionService

logger = logging.getLogger(__name__)
ET = ZoneInfo("America/New_York")


class _PrivateControlUnavailable(PermissionError):
    """Owner-only delivery or panel identity could not be verified."""


class PersonalExecutionCog(commands.Cog):
    def __init__(
        self,
        bot: commands.Bot,
        *,
        service: PersonalExecutionService,
        discord_ids: dict,
        guild_id: int,
        channel_id: int,
        owner_user_id: int,
        reconcile_seconds: int,
    ) -> None:
        self.bot = bot
        self.service = service
        self.discord_ids = discord_ids
        self.guild_id = guild_id
        self.channel_id = channel_id
        self.owner_user_id = owner_user_id
        self._view = PersonalExecutionControlView(self)
        self._panel_lock = asyncio.Lock()
        self._panel_move: asyncio.Task | None = None
        self._event_lock = asyncio.Lock()
        self._reconcile_lock = asyncio.Lock()
        self._last_success = float("-inf")
        self._check_recovery = True
        self._failure_active = False
        self.reconcile_loop.change_interval(seconds=reconcile_seconds)
        self.panel_loop.start()
        self.reconcile_loop.start()
        self.daily_summary_loop.start()

    def cog_unload(self) -> None:
        if self._panel_move:
            self._panel_move.cancel()
        self.panel_loop.cancel()
        self.reconcile_loop.cancel()
        self.daily_summary_loop.cancel()
        self._view.stop()

    def _channel(self, *, account_records: bool = False) -> discord.TextChannel:
        # Never fall back to a generic channel lookup or a DM. Re-read the guild's
        # current permissions after asynchronous work, immediately before delivery.
        try:
            guild = self.bot.get_guild(self.guild_id)
            if (
                not self.bot.is_ready()
                or guild is None
                or guild.unavailable
                or not self.owner_user_id
                or guild.owner_id != self.owner_user_id
                or guild.me is None
                or self.bot.user is None
                or self.bot.user.id != guild.me.id
            ):
                raise _PrivateControlUnavailable
            key, name = (
                ("one_k_challenge", "💰・真实账户记录")
                if account_records
                else ("moomoo_trading", "💹・交易控制")
            )
            expected = self.discord_ids["channels"][key] if account_records else self.channel_id
            channel = private_channel(guild, self.discord_ids, key, name, require_files=False)
            if channel.id != expected or channel.guild.id != self.guild_id:
                raise _PrivateControlUnavailable
            return channel
        except Exception:
            raise _PrivateControlUnavailable from None

    def _our_message(self, message: discord.Message) -> bool:
        return (
            message.channel.id == self.channel_id
            and message.webhook_id is None
            and self.bot.user is not None
            and message.author.id == self.bot.user.id
        )

    async def authorize(self, interaction: discord.Interaction) -> bool:
        if (
            interaction.guild_id != self.guild_id
            or interaction.channel_id != self.channel_id
            or interaction.user.id != self.owner_user_id
            or interaction.message is None
        ):
            return False
        try:
            self._channel()
            async with self.service.database.session() as session:
                config = await session.get(GuildConfig, self.guild_id)
                current = config.moomoo_panel_message_id if config else None
            self._channel()
            return (
                current is not None
                and current == interaction.message.id
                and self._our_message(interaction.message)
            )
        except Exception as exc:
            logger.warning("event=personal_control_denied error_type=%s", type(exc).__name__)
            return False

    @tasks.loop(seconds=30)
    async def panel_loop(self) -> None:
        try:
            await self.refresh_panel()
        except Exception as exc:
            logger.warning(
                "event=personal_execution_panel_refresh_failed error_type=%s",
                type(exc).__name__,
            )

    @panel_loop.before_loop
    async def before_panel_loop(self) -> None:
        await self.bot.wait_until_ready()
        await self.service.ensure_settings()

    @tasks.loop(seconds=15)
    async def reconcile_loop(self) -> None:
        await self.reconcile_now()

    @reconcile_loop.before_loop
    async def before_reconcile_loop(self) -> None:
        await self.bot.wait_until_ready()

    @tasks.loop(time=time(hour=16, minute=15, tzinfo=ET))
    async def daily_summary_loop(self) -> None:
        try:
            await self._send_daily_summary()
        except Exception as exc:
            logger.warning("event=personal_summary_failed error_type=%s", type(exc).__name__)

    async def _send_daily_summary(self) -> None:
        self._channel()
        if getattr(self.service, "flow_only", False) is True:
            # The private broker mirror already reports real P/L. A quote-only
            # rehearsal must never contribute a second, misleading zero P/L.
            return
        now = discord.utils.utcnow().astimezone(ET)
        summary_id, snapshot, already_published = await self.service.daily_summary(now.date())
        if already_published:
            return
        embed = discord.Embed(title="AXIS · 个人交易日报", color=0x111411)
        embed.description = (
            f"交易日 {snapshot['session_date']}\n"
            f"模式 {'只读验收' if snapshot['execution_mode'] == 'DRY_RUN' else '实盘'}\n"
            f"成交 {snapshot['fills']} 笔 · 持仓 {snapshot['active_positions']} 项\n"
            f"已实现盈亏 ${snapshot['realized_pnl']}"
        )
        message = await self._channel().send(
            embed=embed, allowed_mentions=discord.AllowedMentions.none(), nonce=summary_id.hex[:24]
        )
        await self.service.mark_daily_summary_published(summary_id, message.id)

    @daily_summary_loop.before_loop
    async def before_daily_summary_loop(self) -> None:
        await self.bot.wait_until_ready()

    async def reconcile_now(self) -> bool:
        async with self._reconcile_lock:
            if monotonic() - self._last_success < 4:
                try:
                    self._channel()
                except _PrivateControlUnavailable:
                    return False
                return True
            return await self._reconcile_once()

    async def _reconcile_once(self) -> bool:
        try:
            self._channel()
            await self.service.reconcile()
            await self._dispatch_events()
            await self.refresh_panel()
            if self._failure_active or self._check_recovery:
                alerts = self.bot.get_cog("SystemAlertsCog")
                if alerts is not None:
                    await alerts.report_recovery(
                        service="Moomoo Personal Execution",
                        error_type="MOOMOO_PERSONAL_RECONCILIATION_FAILED",
                        affected="Owner-only personal execution",
                    )
                    self._check_recovery = False
                self._failure_active = False
            self._last_success = monotonic()
            return True
        except _PrivateControlUnavailable:
            logger.warning("event=personal_control_delivery_blocked")
            return False
        except Exception as exc:
            code = exc.code if isinstance(exc, PersonalBrokerError) else type(exc).__name__
            if not self._failure_active:
                alerts = self.bot.get_cog("SystemAlertsCog")
                if alerts is not None:
                    await alerts.report_failure(
                        severity="ERROR",
                        service="Moomoo Personal Execution",
                        error_type="MOOMOO_PERSONAL_RECONCILIATION_FAILED",
                        affected="Owner-only personal execution",
                        detail=str(code)[:200],
                    )
            self._failure_active = True
            logger.warning("event=personal_execution_reconcile_failed code=%s", code)
            return False

    def _is_panel(self, message: discord.Message) -> bool:
        return bool(
            self._our_message(message)
            and message.embeds
            and message.embeds[0].title in {PANEL_TITLE, LEGACY_TITLE}
        )

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if (
            message.channel.id != self.channel_id
            or not message.guild
            or message.guild.id != self.guild_id
            or message.flags.ephemeral
            or self._is_panel(message)
        ):
            return
        # Reconciliation already moves the panel at the end of a notification batch.
        if self._our_message(message) and self._event_lock.locked():
            return
        if self._panel_move is None or self._panel_move.done():
            self._panel_move = asyncio.create_task(self._move_after_messages())

    async def _move_after_messages(self) -> None:
        await asyncio.sleep(0.8)
        try:
            await self.refresh_panel()
        except Exception as exc:
            logger.warning("event=personal_panel_move_failed error_type=%s", type(exc).__name__)

    async def refresh_panel(self) -> None:
        """Publish first, commit the active ID, then retire only our old control panels."""
        async with self._panel_lock:
            self._channel()
            status = await self.service.status()
            embed = personal_control_embed(status)
            self._view.sync_start_button(status)
            async with self.service.database.session() as session:
                config = await session.get(GuildConfig, self.guild_id, with_for_update=True)
                if config is None:
                    return
                saved = config.moomoo_panel_message_id
                # Recover a previously sent replacement after a crash or a lost response.
                recent = [m async for m in self._channel().history(limit=100)]
                panels = {m.id: m for m in recent if self._is_panel(m)}
                if saved and saved not in panels:
                    try:
                        old = await self._channel().fetch_message(saved)
                    except discord.NotFound as exc:
                        if exc.code != 10008:
                            raise
                    else:
                        if old.id != saved or not self._is_panel(old):
                            raise _PrivateControlUnavailable
                        panels[old.id] = old
                latest = recent[0] if recent else None
                panel = max(panels.values(), key=lambda m: m.id, default=None)
                channel = self._channel()
                params = dict(
                    embed=embed, view=self._view, allowed_mentions=discord.AllowedMentions.none()
                )
                if panel is None or (latest and latest.id > panel.id):
                    nonce = f"pc-{latest.id if latest else saved or channel.id}"
                    panel = await channel.send(nonce=nonce, **params)
                else:
                    await panel.edit(**params)
                if saved != panel.id:
                    config.moomoo_panel_message_id = panel.id
                    await session.commit()
                for previous in panels.values():
                    if previous.id == panel.id:
                        continue
                    self._channel()
                    try:
                        await previous.delete()
                    except discord.NotFound:
                        pass
                    except discord.HTTPException as exc:
                        # Its buttons already fail authorization. Retry on the next refresh.
                        logger.warning("event=personal_panel_retire_failed code=%s", exc.code)

    async def _dispatch_events(self) -> None:
        async with self._event_lock:
            self._channel()
            for event in await self.service.pending_events():
                destination = self._channel(account_records=event.event_type == "FLOW_FUNDS_FAILED")
                await destination.send(
                    embed=event_embed(event.event_type, event.payload),
                    allowed_mentions=discord.AllowedMentions.none(),
                    nonce=event.id.hex[:24],
                )
                await self.service.mark_event_notified(event.id)
