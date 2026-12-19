"""Deliver private weekly, next-session and pre-open plans through the FLOW loop."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta

import discord
from sqlalchemy import select

from app.bot.flow_delivery import private_room
from app.bot.flow_premarket_card import build_card, title
from app.db.models import ScheduledJob
from app.db.session import Database
from app.domain.enums import JobStatus
from app.integrations.flow_premarket import fetch, fetch_closed
from app.services.flow_premarket import Window, window
from app.services.trading_calendar import ET

log = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(ET)


def _due(now: datetime) -> bool:
    return window(now) is not None


async def _existing(room: discord.TextChannel, period: Window) -> int | None:
    """Recover a lost send acknowledgement even when the premarket price has changed."""
    after = period.start - timedelta(seconds=1)
    async for msg in room.history(after=after, limit=None, oldest_first=False):
        if (
            msg.author.id == room.guild.me.id
            and msg.webhook_id is None
            and len(msg.embeds) == 1
            and msg.embeds[0].title == title(period.target, period)
        ):
            return msg.id
    return None


class PremarketPlan:
    def __init__(self, bot: discord.Client, db: Database, ids: dict, host: str, port: int):
        self.bot, self.db, self.ids = bot, db, ids
        self.host, self.port = host, port
        self._done: Window | None = None
        self._retry: datetime | None = None
        self._task: asyncio.Task | None = None

    def schedule(self, now: datetime) -> None:
        period = window(now)
        if (
            not period
            or self._done == period
            or (self._retry and now < self._retry)
            or (self._task and not self._task.done())
        ):
            return
        now = now.astimezone(ET)
        self._retry = now + timedelta(minutes=2 if period.kind == "premarket" else 15)
        self._task = asyncio.create_task(self._run(now, period))

    def _room(self):
        return private_room(self.bot.get_guild(self.ids["guild_id"]), self.ids, "flow_market")

    async def _run(self, now: datetime, period: Window) -> None:
        try:
            left = period.stop - _now()
            async with asyncio.timeout(min(40, left.total_seconds())):
                if await self._publish(now, period):
                    self._done = period
        except Exception as exc:
            log.warning("event=flow_premarket_failed error_type=%s", type(exc).__name__)

    async def _publish(self, now: datetime, period: Window) -> bool:
        day, guild = period.target, self.ids["guild_id"]
        key = f"flow-{period.kind}:{guild}:{day}"
        async with self.db.session() as session:
            if await session.scalar(select(ScheduledJob.id).where(ScheduledJob.dedupe_key == key)):
                return True
        room = self._room()
        message_id = await _existing(room, period)
        market = {}
        if not message_id:
            if period.kind == "premarket":
                market = await fetch(self.host, self.port, now)
            else:
                market = await fetch_closed(
                    self.host, self.port, period.cutoff, weekly=period.kind == "weekly"
                )
        if not message_id and not market:
            log.warning("event=flow_premarket_unavailable")
            return False

        # Reserve the unique key before sending. A failure rolls the reservation back.
        # Do not create an empty FlowSession that the close report could mistake for a trading day.
        async with self.db.session() as session:
            job = ScheduledJob(
                guild_id=guild,
                job_type=f"FLOW_{period.kind.upper()}",
                dedupe_key=key,
                status=JobStatus.RUNNING.value,
                run_at=period.start,
                attempts=1,
            )
            session.add(job)
            await session.flush()
            if not message_id:
                current = _now()
                if window(current) != period:
                    return False
                card = build_card(market, current)
                if card is None:
                    log.warning("event=flow_premarket_invalid")
                    return False
                message = await self._room().send(
                    embed=card, allowed_mentions=discord.AllowedMentions.none()
                )
                message_id = message.id
            job.payload = {"channel_id": room.id, "message_id": message_id}
            job.status = JobStatus.SUCCEEDED.value
            await session.commit()
        log.info("event=flow_premarket_delivered kind=%s day=%s", period.kind, day)
        return True

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
