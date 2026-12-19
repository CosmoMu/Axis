"""Deliver one private pre-open plan per XNYS session via the existing FLOW loop."""

from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, time, timedelta

import discord
from sqlalchemy import select

from app.bot.flow_delivery import private_room
from app.bot.flow_premarket_card import build_card, title
from app.db.models import ScheduledJob
from app.db.session import Database
from app.domain.enums import JobStatus
from app.integrations.flow_premarket import fetch
from app.services.flow_strategy import _close
from app.services.trading_calendar import ET

log = logging.getLogger(__name__)
_START = time(9, 15)
_OPEN = time(9, 30)


def _now() -> datetime:
    return datetime.now(ET)


def _due(now: datetime) -> bool:
    return _START <= now.time() < _OPEN and _close(now.date()) is not None


async def _existing(room: discord.TextChannel, day: date) -> int | None:
    """Recover a lost send acknowledgement even when the premarket price has changed."""
    after = datetime.combine(day, _START, ET) - timedelta(seconds=1)
    async for msg in room.history(after=after, limit=None, oldest_first=False):
        if (
            msg.author.id == room.guild.me.id
            and msg.webhook_id is None
            and len(msg.embeds) == 1
            and msg.embeds[0].title == title(day)
        ):
            return msg.id
    return None


class PremarketPlan:
    def __init__(self, bot: discord.Client, db: Database, ids: dict, host: str, port: int):
        self.bot, self.db, self.ids = bot, db, ids
        self.host, self.port = host, port
        self._done: date | None = None
        self._retry: datetime | None = None
        self._task: asyncio.Task | None = None

    def schedule(self, now: datetime) -> None:
        now = now.astimezone(ET)
        if (
            self._done == now.date()
            or (self._retry and now < self._retry)
            or (self._task and not self._task.done())
            or not _due(now)
        ):
            return
        self._retry = now + timedelta(minutes=2)
        self._task = asyncio.create_task(self._run(now))

    def _room(self):
        return private_room(self.bot.get_guild(self.ids["guild_id"]), self.ids, "flow_market")

    async def _run(self, now: datetime) -> None:
        try:
            left = datetime.combine(now.date(), _OPEN, ET) - _now()
            async with asyncio.timeout(min(40, left.total_seconds())):
                if await self._publish(now):
                    self._done = now.date()
        except Exception as exc:
            log.warning("event=flow_premarket_failed error_type=%s", type(exc).__name__)

    async def _publish(self, now: datetime) -> bool:
        day, guild = now.date(), self.ids["guild_id"]
        key = f"flow-premarket:{guild}:{day}"
        async with self.db.session() as session:
            if await session.scalar(select(ScheduledJob.id).where(ScheduledJob.dedupe_key == key)):
                return True
        room = self._room()
        message_id = await _existing(room, day)
        market = {} if message_id else await fetch(self.host, self.port, now)
        if not message_id and not market:
            log.warning("event=flow_premarket_unavailable")
            return False

        # Reserve the unique key before sending. A failure rolls the reservation back.
        # Do not create an empty FlowSession that the close report could mistake for a trading day.
        async with self.db.session() as session:
            job = ScheduledJob(
                guild_id=guild,
                job_type="FLOW_PREMARKET",
                dedupe_key=key,
                status=JobStatus.RUNNING.value,
                run_at=datetime.combine(day, _START, ET),
                attempts=1,
            )
            session.add(job)
            await session.flush()
            if not message_id:
                current = _now()
                if current.date() != day or not _due(current):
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
        log.info("event=flow_premarket_delivered day=%s", day)
        return True

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
