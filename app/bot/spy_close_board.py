"""Single SPY board in the private market pulse channel, independent of trade alerts."""

from __future__ import annotations

import asyncio
import logging
from copy import deepcopy
from datetime import date, datetime, timedelta

import discord

from app.bot import spy_close_chart, spy_close_delivery
from app.bot.flow_delivery import private_room
from app.db.models import FlowSession
from app.db.session import Database
from app.integrations.spy_close_quotes import SpyCloseDataError, SpyCloseQuotes
from app.market_intelligence.gex_explorer.models import GexSnapshot
from app.services.flow_strategy import Bar
from app.services.spy_close import INTERVAL, Estimate, cycle, estimate
from app.services.trading_calendar import ET

log = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(ET)


def _card(
    updated: datetime,
    close: datetime,
    snapshot: GexSnapshot | None = None,
    result: Estimate | None = None,
    previous: float | None = None,
) -> discord.Embed:
    title = f"{spy_close_delivery.TITLE_PREFIX}{updated:%Y-%m-%d}"
    top = f"**更新于 {updated:%H:%M:%S} ET**　·　收盘 {close:%H:%M} ET"
    if snapshot is None or result is None:
        return discord.Embed(
            title=title,
            color=0xEAC27B,
            description=f"{top}\n\n行情不完整或已过时，暂停本轮估计。",
        ).set_footer(text="AXIS · 盘中每 5 分钟检查一次")
    change = ""
    if previous is not None:
        diff = round(result.center - previous, 2)
        change = f"　·　较上次 {diff:+.2f}" if diff else "　·　较上次持平"
    walls = []
    if snapshot.call_wall is not None:
        walls.append(f"看涨墙 ${snapshot.call_wall:.2f}")
    if snapshot.put_wall is not None:
        walls.append(f"看跌墙 ${snapshot.put_wall:.2f}")
    net = snapshot.net_gex
    exposure = f"{net / 1e8:+,.2f} 亿美元" if abs(net) >= 1e8 else f"{net:+,.2f} 美元"
    card = discord.Embed(
        title=title,
        color=0x5CD7AE,
        description=(
            f"{top}\n\n"
            f"**预估收盘 ${result.center:.2f}**{change}\n"
            f"参考区间 **${result.lower:.2f} – ${result.upper:.2f}**\n"
            f"{snapshot.timestamp_et:%H:%M} 参考价 ${snapshot.spot:.2f}\n\n"
            f"**近价净 GEX　{exposure} / 1%**\n"
            + ("　·　".join(walls) + "\n" if walls else "")
            + result.reason
        ),
    )
    return card.set_footer(
        text=f"AXIS · 每 5 分钟 · {len(snapshot.by_strike)} 档 · 按未平仓量估算 · 区间仅供参考"
    )


class SpyCloseBoard:
    def __init__(self, bot: discord.Client, database: Database, ids: dict, quotes: SpyCloseQuotes):
        self.bot, self.db, self.ids, self.quotes = bot, database, ids, quotes
        self._lock = asyncio.Lock()
        self._update: asyncio.Task | None = None
        self._move: asyncio.Task | None = None
        self._dirty = False
        self._last: datetime | None = None
        self._attempt: datetime | None = None

    def _channel(self):
        guild = self.bot.get_guild(self.ids["guild_id"])
        return private_room(guild, self.ids, "flow_market")

    def schedule(self, bars: tuple[Bar, ...], now: datetime, close: datetime, saved: dict):
        slot = cycle(now, close)
        if not slot or self._last == slot or (self._update and not self._update.done()):
            return
        if saved.get("slot") == slot.isoformat():
            # A restart can miss another channel message while offline.
            self._last = slot
            self._queue_move()
            return
        stamp = now.replace(second=0, microsecond=0)
        if self._attempt == stamp:
            return
        self._attempt = stamp
        previous = None
        if saved.get("slot") == (slot - INTERVAL).isoformat():
            previous = saved.get("latest", {}).get("center")
        self._update = asyncio.create_task(self._refresh(bars, stamp, slot, close, previous))

    def on_message(self, message: discord.Message):
        if (
            message.guild is not None
            and message.guild.id == self.ids["guild_id"]
            and message.channel.id == self.ids["channels"].get("flow_market")
            and self.bot.user
            and not spy_close_delivery.is_board(message, self.bot.user.id)
        ):
            self._queue_move()

    def _queue_move(self):
        self._dirty = True
        if not self._move or self._move.done():
            self._move = asyncio.create_task(self._bottom())

    async def _bottom(self):
        # Coalesce bursts, including messages received during a move. Moving the
        # board must never refresh its data stamp or trigger another OpenD call.
        while self._dirty:
            await asyncio.sleep(2)
            self._dirty = False
            try:
                async with self._lock:
                    day = _now().date()
                    moved = await spy_close_delivery.bump(self._channel(), day)
                    if moved:
                        await self._save(day, moved)
            except Exception as exc:
                log.warning("event=spy_close_move_failed error_type=%s", type(exc).__name__)

    async def _save(self, day: date, message_id: int, slot=None, observation=None):
        # A FLOW writer can commit while the SDK or Discord is busy. Merge into
        # the current row only after delivery, never into the pre-fetch payload.
        async with self.db.session() as session:
            row = await session.get(FlowSession, (self.ids["guild_id"], day), with_for_update=True)
            if not row:
                return
            state = deepcopy(row.payload)
            board = state.setdefault("spy_close", {})
            board["message_id"] = message_id
            if slot:
                board.update(slot=slot.isoformat(), latest=observation)
                board.setdefault("history", {})[slot.strftime("%H:%M")] = observation
            row.payload = state
            await session.commit()

    async def _refresh(self, bars, stamp, slot, close, previous):
        try:
            self._channel()
            if cycle(_now(), close) != slot:
                return
            image, result, snapshot = None, None, None
            try:
                if not bars or bars[-1].ts != stamp:
                    raise ValueError("Missing SPY minute")
                async with asyncio.timeout(20):
                    snapshot = await self.quotes.fetch(stamp, bars[-1].close)
                result = estimate(bars, snapshot, close)
            except Exception as exc:
                code = exc.code if isinstance(exc, SpyCloseDataError) else type(exc).__name__
                log.warning("event=spy_close_unavailable code=%s", code)
            if result:
                try:
                    image = await asyncio.to_thread(
                        spy_close_chart.render, snapshot, result.center, result.lower, result.upper
                    )
                except Exception as exc:
                    log.warning("event=spy_close_chart_failed error_type=%s", type(exc).__name__)
            async with self._lock:
                updated = _now()
                if cycle(updated, close) != slot or updated - stamp >= timedelta(seconds=90):
                    return
                card = _card(updated, close, snapshot, result, previous)
                message_id = await spy_close_delivery.upsert(self._channel(), card, image)
                observation = {"updated": updated.isoformat()}
                if result:
                    observation.update(
                        center=result.center,
                        lower=result.lower,
                        upper=result.upper,
                        spot=snapshot.spot,
                        net_gex=snapshot.net_gex,
                        asof=stamp.isoformat(),
                        strikes=len(snapshot.by_strike),
                    )
                await self._save(slot.date(), message_id, slot, observation)
                self._last = slot
                log.info(
                    "event=spy_close_updated slot=%s data=%s", slot.strftime("%H:%M"), bool(result)
                )
        except Exception as exc:
            log.warning("event=spy_close_failed error_type=%s", type(exc).__name__)

    async def close(self):
        jobs = [t for t in (self._update, self._move) if t]
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
