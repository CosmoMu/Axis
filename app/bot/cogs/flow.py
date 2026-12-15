"""Private FLOW simulation. Only the configured server owner receives trend alerts."""

from __future__ import annotations

import asyncio
import logging
from copy import deepcopy
from datetime import date, datetime, time, timedelta
from time import monotonic

import discord
from discord.ext import commands, tasks
from sqlalchemy import select

from app.bot import flow_cards
from app.bot.flow_chart import render_flow_chart
from app.bot.flow_delivery import (
    ROOMS,
    TRACKER,
    daily_card,
    deliver,
    find_delivery,
    option_room,
    owner_dm,
    private_room,
    tracking_card,
    trade_card,
    trend_daily_card,
    trend_trade_card,
)
from app.db.models import FlowSession
from app.db.session import Database
from app.integrations.flow_quotes import SYMBOLS, FlowQuotes, PollQuotes
from app.services.flow import advance, finish, restore_signal
from app.services.flow_shadow import PLANS, observe, settle_shadow
from app.services.flow_watch import observe_watch, unpack, watch_marker
from app.services.flow_weighted import ACTIVE, TREND
from app.services.trading_calendar import ET, TradingCalendarService

logger = logging.getLogger(__name__)
OWNER_DM = "trend_owner_dm"


class FlowCog(commands.Cog):
    def __init__(
        self,
        bot: commands.Bot,
        database: Database,
        ids: dict,
        feed: FlowQuotes,
        *,
        trend_owner_id: int | None = None,
    ):
        self.bot = bot
        self.database = database
        self.ids = ids
        self.feed = feed
        self.trend_owner_id = trend_owner_id
        self.retry_close = None
        self.calendar = TradingCalendarService()
        self.last = None
        self.finished = None
        self.checked = None
        self.retry_prior = None

    async def cog_load(self):
        self.monitor.start()
        logger.info("event=flow_simulation_started mode=private_paper strategy=%s", ACTIVE.key)

    async def cog_unload(self):
        self.monitor.cancel()
        await self.feed.close()

    @tasks.loop(seconds=8)
    async def monitor(self):
        if not self.bot.is_ready():
            return
        try:
            await self.tick(datetime.now(ET))
        except Exception as exc:
            logger.warning("event=flow_tick_failed error_type=%s", type(exc).__name__)

    @monitor.before_loop
    async def wait(self):
        await self.bot.wait_until_ready()
        guild = self.bot.get_guild(self.ids["guild_id"])
        try:
            for key in ROOMS:
                private_room(guild, self.ids, key)
        except (AttributeError, KeyError, PermissionError, ValueError) as exc:
            logger.warning("event=flow_preflight_failed error_type=%s", type(exc).__name__)
        else:
            logger.info(
                "event=flow_ready rooms=%d primary=%s silent_comparisons=%d",
                len(ROOMS),
                ACTIVE.key,
                len(PLANS),
            )

        if self.trend_owner_id:
            try:
                await owner_dm(self.bot, self.ids["guild_id"], self.trend_owner_id)
            except Exception as exc:
                logger.warning("event=flow_trend_dm_unavailable error_type=%s", type(exc).__name__)
            else:
                logger.info(
                    "event=flow_trend_ready strategy=%s delivery=owner_dm mode=paper", TREND.key
                )

    @staticmethod
    async def compare(state, bars=None, now=None, close=None):
        # Run only on the bars already obtained. Discard incomplete writes if a
        # comparison fails. The real-time W1 card path must remain usable.
        snapshot = {"shadow": deepcopy(state["shadow"])} if "shadow" in state else {}
        try:
            if bars is None:
                settle_shadow(snapshot)
            else:
                await asyncio.to_thread(observe, snapshot, bars, now, close)
        except Exception as exc:
            logger.warning("event=flow_shadow_failed error_type=%s", type(exc).__name__)
            state["shadow_errors"] = state.get("shadow_errors", 0) + 1
        else:
            if "shadow" in snapshot:
                state["shadow"] = snapshot["shadow"]

    def _needs_close(self, state: dict) -> bool:
        if not state.get("receipts", {}).get("daily"):
            return True
        # A W1 receipt cannot settle the separate owner ledger. Never create one for a past day.
        trend = state.get("trend")
        return bool(
            self.trend_owner_id
            and trend
            and trend.get("owner_id") == self.trend_owner_id
            and not trend.get("receipts", {}).get("daily")
        )

    @staticmethod
    def _count(state: dict, bars: dict, now: datetime, close: datetime) -> None:
        minute = now.replace(second=0, microsecond=0).isoformat()
        if state.get("minute") != minute:
            state["minute"] = minute
            state["observed"] = state.get("observed", 0) + 1
            opened = close.replace(hour=9, minute=30)
            state["expected"] = int((close - opened).total_seconds() // 60) - 1
        if len(bars) < len(SYMBOLS) and now.second >= 20 and state.get("gap") != minute:
            state["gap"] = minute
            if not bars and "owner_id" not in state:
                logger.warning("event=flow_market_data_unavailable")
            state["incomplete"] = state.get("incomplete", 0) + 1

    async def _advance_plans(self, state, bars, now, close):
        guild = self.bot.get_guild(self.ids["guild_id"]) if self.trend_owner_id else None
        enabled = (
            guild is not None
            and guild.id == self.ids["guild_id"]
            and guild.owner_id == self.trend_owner_id
            and not state.get("finished")
        )
        feed = PollQuotes(self.feed) if enabled else self.feed
        await advance(state, bars, feed, now, close, weighted=True)
        self._count(state, bars, now, close)
        if not enabled:
            return
        trend = deepcopy(state.get("trend", {"owner_id": self.trend_owner_id, "trades": []}))
        if trend.get("owner_id") != self.trend_owner_id:
            logger.warning("event=flow_trend_owner_changed")
            return
        # Both plans see the same minute and book. A failed secondary calculation must
        # never roll back a W1 fill or create a partial option trade.
        try:
            await advance(trend, bars, feed, now, close, weighted=True, plan=TREND)
        except Exception as exc:
            logger.warning("event=flow_trend_failed error_type=%s", type(exc).__name__)
            trend = state.setdefault("trend", {"owner_id": self.trend_owner_id, "trades": []})
            if trend.get("error_minute") != state["minute"]:
                trend["error_minute"] = state["minute"]
                trend["errors"] = trend.get("errors", 0) + 1
            trend["expected"] = state["expected"]
        else:
            self._count(trend, bars, now, close)
            state["trend"] = trend

    async def tick(self, now: datetime):
        today = now.date()
        if today != self.checked and (self.retry_prior is None or now >= self.retry_prior):
            # A restart after close must not settle yesterday with today's prices.
            async with self.database.session() as session:
                previous = await session.scalar(
                    select(FlowSession)
                    .where(
                        FlowSession.guild_id == self.ids["guild_id"],
                        FlowSession.session_date < today,
                    )
                    .order_by(FlowSession.session_date.desc())
                    .limit(1)
                )
            self.checked = today
            if previous and self._needs_close(previous.payload):
                try:
                    await self.settle(previous.session_date)
                except Exception as exc:
                    logger.warning(
                        "event=flow_prior_close_failed error_type=%s", type(exc).__name__
                    )
                    self.checked = None
                    self.retry_prior = now + timedelta(minutes=2)
        if (
            self.finished == today
            or now.time() < time(9, 31)
            or not self.calendar.is_trading_day(today)
        ):
            return
        close = self.calendar.session_close(today).astimezone(ET)
        minute = now.replace(second=0, microsecond=0)
        if now >= close:
            if self.retry_close and now < self.retry_close:
                return
            await self.feed.close()
            self.retry_close = now + timedelta(minutes=2)
            await self.settle(today)
            self.retry_close = None
            self.finished = today
            return
        if now.second < 4 or self.last == minute:
            return
        started = monotonic()
        bars = await self.feed.bars(now)
        async with self.database.session() as session:
            identity = (self.ids["guild_id"], today)
            row = await session.get(FlowSession, identity, with_for_update=True)
            if row is None:
                row = FlowSession(guild_id=identity[0], session_date=today, payload={})
                session.add(row)
            state = deepcopy(row.payload)
            await self._advance_plans(state, bars, now, close)
            await self.compare(state, bars, now, close)
            row.payload = state
            await session.commit()
        retry = len(bars) < len(SYMBOLS) and now.second < 20
        pending = any(
            "reason" in t and not t.get("unpriced") and "exit_at" not in t and not t.get("proxy")
            for book in (state, state.get("trend", {}))
            for t in book.get("trades", [])
        )
        await self.publish(today, bars, now, dashboard=not retry, started=started)
        if not (retry or pending):
            self.last = minute

    async def settle(self, day: date):
        async with self.database.session() as session:
            row = await session.get(FlowSession, (self.ids["guild_id"], day), with_for_update=True)
            if not row or not self._needs_close(row.payload):
                return
            state = deepcopy(row.payload)
            finish(state)
            if "trend" in state:
                finish(state["trend"])
            await self.compare(state)
            row.payload = state
            await session.commit()
        await self.publish(day, {}, datetime.now(ET), dashboard=False)

    async def publish(self, day, bars, now, *, dashboard, started=None):
        guild = self.bot.get_guild(self.ids["guild_id"])
        if not guild:
            raise RuntimeError("FLOW guild unavailable")
        async with self.database.session() as session:
            row = await session.get(FlowSession, (guild.id, day), with_for_update=True)
            state = deepcopy(row.payload)
            receipts = state.setdefault("receipts", {})
            trend = state.get("trend")
            failures = set()

            async def send(key, marker, card, image=None, slot=None, *, silent=False):
                direct = key == OWNER_DM
                book = trend if direct else state
                sent = book.setdefault("receipts", {})
                existing = sent.get(marker)
                if existing == "deleted" or (
                    existing and (slot is None or sent.get(marker + "_slot") == slot)
                ):
                    return
                try:
                    if direct:
                        channel = await owner_dm(self.bot, guild.id, self.trend_owner_id)
                    else:
                        channel = private_room(guild, self.ids, key)
                    options = {"silent": True} if silent else {}
                    message = await deliver(
                        channel, card, image=image, existing=existing, **options
                    )
                    sent[marker] = message.id
                    if slot is not None:
                        sent[marker + "_slot"] = slot
                except discord.NotFound:
                    if existing:
                        sent[marker] = "deleted"
                    else:
                        failures.add(key)
                except Exception as exc:
                    failures.add(key)
                    logger.warning(
                        "event=flow_delivery_failed room=%s error_type=%s", key, type(exc).__name__
                    )

            async def publish_trades(book, *, direct=False):
                sent = book.setdefault("receipts", {})
                render = trend_trade_card if direct else trade_card
                for i, trade in enumerate(book["trades"]):
                    if trade.get("missed_entry"):
                        continue
                    symbol = trade["symbol"]
                    key = OWNER_DM if direct else option_room(symbol)
                    signal = restore_signal(trade)
                    marker = f"entry{i}"
                    deadline = signal.ts + timedelta(minutes=1)
                    elapsed = monotonic() - started if direct and started is not None else 0
                    if marker not in sent and (
                        "reason" in trade or now + timedelta(seconds=elapsed) >= deadline
                    ):
                        # Look for a lost DM receipt after a crash. Never send a stale entry
                        # or follow an unseen signal with an orphan exit or a claimed win.
                        if direct:
                            channel = await owner_dm(self.bot, guild.id, self.trend_owner_id)
                            matched = await find_delivery(channel, render(trade))
                            if matched:
                                sent[marker] = matched.id
                        if marker not in sent:
                            trade["missed_entry"] = True
                            continue
                    if "reason" in trade:
                        settled = "exit_at" in trade or trade.get("unpriced", False)
                        await send(key, f"exit{i}", render(trade, closed=True), slot=int(settled))
                    elif marker not in sent:
                        image = None
                        if bars.get(symbol):
                            try:
                                image = await asyncio.to_thread(
                                    render_flow_chart, symbol, bars[symbol], signal
                                )
                            except Exception as exc:
                                logger.warning(
                                    "event=flow_chart_failed error_type=%s", type(exc).__name__
                                )
                        await send(key, marker, render(trade), image)

            await publish_trades(state)
            if trend and self.trend_owner_id and trend.get("owner_id") == self.trend_owner_id:
                try:
                    await publish_trades(trend, direct=True)
                    if trend.get("finished") and OWNER_DM not in failures:
                        await send(OWNER_DM, "daily", trend_daily_card(day, trend))
                except Exception as exc:
                    failures.add(OWNER_DM)
                    logger.warning(
                        "event=flow_trend_delivery_failed error_type=%s", type(exc).__name__
                    )
            if state.get("finished"):
                if receipts.get(TRACKER) and receipts.get(TRACKER) != "deleted":
                    await send(
                        TRACKER,
                        TRACKER,
                        tracking_card(day, state, {}, now, self.ids),
                        slot="closed",
                    )
                if failures <= {OWNER_DM}:
                    await send("flow_results", "daily", daily_card(day, state))
            elif dashboard:
                slot = now.hour * 60 + now.minute
                if receipts.get(TRACKER) != "deleted" and receipts.get(TRACKER + "_slot") != slot:
                    await send(
                        TRACKER, TRACKER, tracking_card(day, state, bars, now, self.ids), slot=slot
                    )
                for fn, interval in (
                    (flow_cards.market, 5),
                    (flow_cards.radar, 1),
                    (flow_cards.research, 30),
                ):
                    key = "flow_" + fn.__name__
                    slot = (now.hour * 60 + now.minute) // interval
                    if receipts.get(key) != "deleted" and receipts.get(key + "_slot") != slot:
                        card = fn(bars, now)
                        await send(key, key, card, slot=slot)

            # Preserve the W1 dispatch order and keep observations out of every trade ledger.
            if dashboard or state.get("finished"):
                try:
                    state["watch"] = await asyncio.to_thread(
                        observe_watch, state, bars, now, SYMBOLS
                    )
                    radar_id = receipts.get("flow_radar")
                    room_id = self.ids.get("channels", {}).get("flow_radar")
                    link = None
                    if room_id and isinstance(radar_id, int):
                        link = f"https://discord.com/channels/{guild.id}/{room_id}/{radar_id}"
                    for item in state["watch"]["events"]:
                        if item.get("missed"):
                            continue
                        event = unpack(item)
                        marker = watch_marker(event)
                        elapsed = monotonic() - started if started is not None else 0
                        if marker not in receipts and (
                            state.get("finished")
                            or now + timedelta(seconds=elapsed) >= event.ts + timedelta(minutes=1)
                        ):
                            item["missed"] = True
                            continue
                        if receipts.get(marker + "_slot") == item["slot"]:
                            continue
                        card = flow_cards.watch_card(item, event, link)
                        await send("flow_radar", marker, card, slot=item["slot"], silent=True)
                except Exception as exc:
                    logger.warning("event=flow_watch_failed error_type=%s", type(exc).__name__)
            row.payload = state
            await session.commit()
            if failures:
                raise RuntimeError("Incomplete FLOW deliveries")
