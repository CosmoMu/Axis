"""Intraday strategy cards and the separately gated Owner execution hook."""

from __future__ import annotations

import asyncio
import logging
from copy import deepcopy
from datetime import date, datetime, time, timedelta
from decimal import Decimal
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
    plan_card,
    private_channel,
    private_room,
    tracking_card,
    trade_card,
    trend_daily_card,
    trend_trade_card,
)
from app.bot.flow_etf_cards import publish_etf
from app.bot.flow_lotto_card import publish_lotto
from app.bot.flow_opening import opening_card, opening_change, opening_chart
from app.bot.flow_premarket import PremarketPlan
from app.bot.flow_retest_cards import publish_retests
from app.bot.flow_spxw_lookup import SpxwLookup
from app.bot.spy_close_board import SpyCloseBoard
from app.db.models import FlowSession
from app.db.session import Database
from app.integrations.flow_quotes import MAX_SNAPSHOT_AGE, FlowQuotes, PollQuotes
from app.integrations.spy_close_quotes import SpyCloseQuotes
from app.services import flow_lotto, flow_retest
from app.services.flow import (
    DYNAMIC_HOLD,
    ETF_RULE,
    MULTI_RULES,
    advance,
    finish,
    needs_quotes,
    restore_signal,
    scan_entries,
)
from app.services.flow_etf import advance_etf, reconcile_entries, sample_delivered
from app.services.flow_etf_review import etf_review
from app.services.flow_execution import FlowExecution
from app.services.flow_opening import opening_snapshot, previous_session
from app.services.flow_opening_rules import LIVE_MODE, board_active, cut_time, update_board
from app.services.flow_plan import CONTROLS, PRIMARY, premium_targets
from app.services.flow_portfolio import daily as review_portfolio
from app.services.flow_universe import (
    ACTIVE_ETFS,
    HOT_LIMIT,
    HOT_SOURCE,
    extra_symbols,
    live_equities,
    live_symbols,
    session_symbols,
)
from app.services.flow_watch import PARTIAL_AT, observe_watch, unpack, watch_marker
from app.services.flow_weighted import ACTIVE, TREND
from app.services.trading_calendar import ET, TradingCalendarService

logger = logging.getLogger(__name__)


def shared_signal(a: dict, b: dict) -> bool:
    """Only combine identical quote observations, never a later re-entry."""
    if not a.get("code") or a.get("proxy") or b.get("proxy"):
        return False
    if any(a.get(k) != b.get(k) for k in ("symbol", "code", "entry", "entry_at")):
        return False
    if a.get("hold_rule") != b.get("hold_rule") or (
        a.get("hold_rule") and a.get("breakout_level") != b.get("breakout_level")
    ):
        return False
    return all(
        a["signal"][k] == b["signal"][k]
        for k in ("ts", "direction", "reference", "target", "stop", "max_minutes")
    )


def _shared_entries(state: dict, trend: dict | None) -> dict[int, int]:
    if not trend:
        return {}
    pairs = {}
    for i, a in enumerate(state["trades"]):
        if a.get("missed_entry") or a.get("opening_shadow") or a.get("etf_shadow"):
            continue
        for j, b in enumerate(trend["trades"]):
            if (
                b.get("missed_entry")
                or b.get("etf_shadow")
                or b.get("opening_shadow")
                or b.get("entry_rule") in MULTI_RULES
                or not shared_signal(a, b)
            ):
                continue
            # Existing separate messages keep their own links. A fresh pair is
            # delivered once by the opening-range strategy, in the same transaction.
            first = state["receipts"].get(f"entry{i}")
            second = trend.get("receipts", {}).get(f"entry{j}")
            if first == second and first != "deleted":
                pairs[i] = j
            break
    return pairs


def _same_exit(a: dict, b: dict) -> bool:
    return all(a.get(k) == b.get(k) for k in ("reason", "trigger", "exit", "exit_at", "unpriced"))


class FlowCog(commands.Cog):
    def __init__(
        self,
        bot: commands.Bot,
        database: Database,
        ids: dict,
        feed: FlowQuotes,
        *,
        spy_close: SpyCloseQuotes | None = None,
        premarket: PremarketPlan | None = None,
        trend_enabled: bool = False,
        opening_enabled: bool = False,
        etf_enabled: bool = False,
        multi_only: bool = False,
        early_entry: bool = False,
        personal_flow: FlowExecution | None = None,
        reference_equity_usd: Decimal | None = None,
    ):
        self.bot = bot
        self.database = database
        self.ids = ids
        self.feed = feed
        self.spy_close = SpyCloseBoard(bot, database, ids, spy_close) if spy_close else None
        self.premarket = premarket
        self.lookup_spxw = SpxwLookup()
        self._sample: asyncio.Task | None = None
        self._hot_day: date | None = None
        self._hot: dict = {}
        self._hot_retry: datetime | None = None
        self._reviewed: date | None = None
        self._retry_review: datetime | None = None
        self.trend_enabled = trend_enabled
        self.opening_enabled = opening_enabled
        self.etf_enabled = etf_enabled and trend_enabled
        # An explicit release choice. No leaderboard or model can change this.
        self.multi_only = multi_only
        self.early_entry = early_entry and self.etf_enabled
        self.personal_flow = personal_flow
        self._cut: datetime | None = None
        self._opening: dict[str, dict] = {}
        if opening_enabled:
            feed.opening_enabled = True
            if isinstance(feed, FlowQuotes) and feed.journal:
                feed.journal.opening_enabled = True
        self.targets = premium_targets(reference_equity_usd)
        self.retry_close = None
        self.calendar = TradingCalendarService()
        self.last = None
        self.finished = None
        self.checked = None
        self.retry_prior = None

    async def cog_load(self):
        self.monitor.start()
        if self.opening_enabled:
            logger.info(
                "event=flow_opening_enabled live=%s policy=%s symbols=%d",
                TREND.key if self.trend_enabled else ACTIVE.key,
                LIVE_MODE,
                len(ACTIVE_ETFS),
            )
        logger.info(
            "event=flow_controls_ready primary=%s controls=%d hold_rule=%s",
            PRIMARY,
            len(CONTROLS) + 1,
            DYNAMIC_HOLD,
        )
        logger.info(
            "event=flow_retests_ready mode=%s scope=equities",
            "shadow" if self.etf_enabled or self.multi_only else "quotes_only",
        )
        if self.multi_only:
            logger.info(
                "event=flow_front_policy primary=%s auto_switch=false",
                ("warning_v2" if self.early_entry else "multi_531")
                if self.etf_enabled else "disabled",
            )
        logger.info("event=flow_alerts_started mode=quotes_only strategy=%s", ACTIVE.key)

    async def cog_unload(self):
        self.monitor.cancel()
        if self.premarket:
            await self.premarket.close()
        if self.spy_close:
            await self.spy_close.close()
        if self._sample is not None:
            self._sample.cancel()
            await asyncio.gather(self._sample, return_exceptions=True)
        await self.feed.close()

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if self.spy_close:
            self.spy_close.on_message(message)
        if self.etf_enabled:
            await self.lookup_spxw(message, self.ids, self.feed, datetime.now(ET))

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
                "event=flow_ready rooms=%d primary=%s",
                len(ROOMS),
                ACTIVE.key,
            )
            if self.premarket:
                logger.info(
                    "event=flow_premarket_ready room=flow_market start=09:15_ET "
                    "next_session=close+15m weekly=Sat_10:00_ET symbols=SPY,QQQ"
                )
            if self.etf_enabled:
                logger.info("event=flow_etf_ready symbols=QQQ,SPY mode=channel_alerts controls=2")
                logger.info(
                    "event=flow_equity_multi_ready fixed=%d hot_max=%d mode=quotes_only",
                    len(live_equities()),
                    HOT_LIMIT,
                )
                logger.info(
                    "event=flow_spy_lotto_ready before_close=15 mode=%s",
                    "shadow" if self.multi_only else "quotes_only",
                )
                logger.info("event=flow_spxw_ready mode=delta_reference room=%s", TRACKER)
            if self.trend_enabled:
                logger.info(
                    "event=flow_trend_ready strategy=%s delivery=channels mode=quotes_only",
                    TREND.key,
                )

    def _channel_trend(self, state: dict) -> dict | None:
        # Never replay a private trade or use a DM receipt to edit a guild message.
        trend = state.get("trend")
        if (
            self.trend_enabled
            and trend
            and trend.get("delivery") == "channels"
            and "owner_id" not in trend
        ):
            return trend
        return None

    @staticmethod
    def _opening_daily(state: dict) -> bool:
        """Old W1 trades keep their own report. Do not post empty control reports."""
        return not state.get("etf_watch", {}).get("equity_since") or any(
            not (t.get("opening_shadow") or t.get("etf_shadow") or t.get("missed_entry"))
            for t in state.get("trades", ())
        )

    def _needs_close(self, state: dict) -> bool:
        if self._opening_daily(state) and not state.get("receipts", {}).get("daily"):
            return True
        trend = self._channel_trend(state)
        return bool(
            trend
            and (
                not trend.get("receipts", {}).get("daily")
                or (self.etf_enabled and flow_lotto.pending_close(state))
            )
        )

    @staticmethod
    def _count(state: dict, bars: dict, now: datetime, close: datetime) -> None:
        minute = now.replace(second=0, microsecond=0).isoformat()
        if state.get("minute") != minute:
            state["minute"] = minute
            state["observed"] = state.get("observed", 0) + 1
            opened = close.replace(hour=9, minute=30)
            state["expected"] = int((close - opened).total_seconds() // 60) - 1
        if (
            not all(bars.get(s) for s in live_symbols())
            and now.second >= PARTIAL_AT
            and state.get("gap") != minute
        ):
            state["gap"] = minute
            if not bars and "delivery" not in state:
                logger.warning("event=flow_market_data_unavailable")
            state["incomplete"] = state.get("incomplete", 0) + 1

    def _opening_context(self, bars: dict, now: datetime) -> dict | None:
        if not self.opening_enabled or not board_active(now):
            return None
        cut = cut_time(now)
        if cut != self._cut:
            self._cut, self._opening = cut, {}
        for symbol in ACTIVE_ETFS:
            if symbol in self._opening or not bars.get(symbol):
                continue
            try:
                previous = getattr(self.feed, "prior_bars", {})
                prior = previous.get(symbol, []) if isinstance(previous, dict) else []
                if snap := opening_snapshot(bars[symbol], prior, cut):
                    self._opening[symbol] = snap
            except Exception as exc:
                logger.warning("event=flow_opening_failed error_type=%s", type(exc).__name__)
        return self._opening

    async def _opening_board(self, state, guild, now):
        """Keep a single mutable card and issue only fresh, confirmed changes."""
        if not self._opening or cut_time(now) != self._cut or not board_active(now):
            return
        receipts = state["receipts"]
        existing = receipts.get("opening")
        book = deepcopy(state.get("opening_board", {}))
        version, changes = update_board(book, now, self._opening)
        failure = None
        if version and existing != "deleted" and receipts.get("opening_slot") != version:
            try:
                card = opening_card(self._opening)
                image = await asyncio.to_thread(opening_chart, self._opening)
                channel = private_room(guild, self.ids, "flow_market")
                msg = await deliver(channel, card, existing=existing, image=image)
                receipts["opening"] = msg.id
                receipts["opening_slot"] = version
            except discord.NotFound as exc:
                if existing:
                    receipts["opening"] = "deleted"
                else:
                    failure = exc
            except Exception as exc:
                # A failed chart edit must not suppress a fresh text confirmation.
                failure = exc
        for symbol, old, current in changes:
            marker = f"opening_{symbol}_{current['asof']}"
            try:
                if marker not in receipts:
                    channel = private_room(guild, self.ids, "flow_market")
                    alert = opening_change(symbol, current, old)
                    if isinstance(board_id := receipts.get("opening"), int):
                        alert.url = (
                            f"https://discord.com/channels/{guild.id}/{channel.id}/{board_id}"
                        )
                    msg = await deliver(channel, alert)
                    receipts[marker] = msg.id
                book["alerts"][symbol].append(current["asof"])
            except Exception as exc:
                failure = exc
        if failure is not None:
            # Persist successful receipts, but retry the transition from the prior
            # snapshot on the next tick while the confirmation minute is fresh.
            raise failure
        state["opening_board"] = book

    async def _advance_plans(self, state, bars, now, close, *, started=None):
        enabled = self.trend_enabled and not state.get("finished")
        feed = PollQuotes(self.feed)
        snapshots = self._opening_context(bars, now)
        shadow_first = (
            self.opening_enabled
            and enabled
            and ("trend" not in state or self._channel_trend(state) is not None)
        )
        await advance(
            state,
            bars,
            feed,
            now,
            close,
            weighted=True,
            quotes_only=True,
            budgeted=True,
            targets=self.targets,
            opening=snapshots,
            shadow_first=shadow_first,
            defer_multi=self.etf_enabled or self.multi_only,
        )
        self._count(state, bars, now, close)
        if not enabled:
            return
        if "trend" not in state:
            state["trend"] = {"delivery": "channels", "trades": []}
        ledger = self._channel_trend(state)
        if ledger is None:
            return
        trend = deepcopy(ledger)
        # Both plans see the same minute and book. A failed secondary calculation must
        # never roll back the first strategy or create an incomplete signal.
        try:
            await advance(
                trend,
                bars,
                feed,
                now,
                close,
                weighted=True,
                plan=TREND,
                defer_multi=self.etf_enabled or self.multi_only,
                quotes_only=True,
                budgeted=True,
                targets=self.targets,
                opening=snapshots,
            )
        except Exception as exc:
            logger.warning("event=flow_trend_failed error_type=%s", type(exc).__name__)
            trend = ledger
            if trend.get("error_minute") != state["minute"]:
                trend["error_minute"] = state["minute"]
                trend["errors"] = trend.get("errors", 0) + 1
            trend["expected"] = state["expected"]
        else:
            self._count(trend, bars, now, close)
            state["trend"] = trend
            if self.etf_enabled:
                try:
                    await advance_etf(
                        state,
                        bars,
                        feed,
                        self.targets,
                        now,
                        close,
                        live=True,
                        early_entry=self.early_entry,
                        opening=snapshots,
                        started=started,
                    )
                except Exception as exc:
                    logger.warning("event=flow_etf_failed error_type=%s", type(exc).__name__)
                    return None
            return feed

    async def _after_close(self, now: datetime) -> None:
        """Use the existing FLOW session close. No network, orders, or channel messages."""
        journal = getattr(self.feed, "journal", None)
        if not journal or self._reviewed == now.date():
            return
        if self._retry_review and self._retry_review > now:
            return
        self._retry_review = now + timedelta(minutes=5)
        try:
            output = journal.directory.parent / "flow" / "single" / "daily"
            report = await asyncio.to_thread(review_portfolio, journal.directory, output, now)
            if report and report["session"] == str(now.date()) and not report.get("opening_retry"):
                self._reviewed = now.date()
                logger.info("event=flow_shadow_review_ready following=%s", report["following"])
        except Exception as exc:
            logger.warning("event=flow_shadow_review_failed error_type=%s", type(exc).__name__)

    async def _compare_spy(self, before: dict, state: dict, now: datetime, started: float) -> None:
        """Freeze the comparison in the same transaction as a newly selected contract."""
        old_count = len(before.get("trend", {}).get("trades", ()))
        records = [
            trade
            for trade in state["trend"].get("trades", [])[old_count:]
            if trade.get("symbol") == "SPY"
            and trade.get("entry_rule") == ETF_RULE
            and not (
                trade.get("opening_shadow") or trade.get("etf_shadow") or trade.get("missed_entry")
            )
        ]
        item = state.get(flow_lotto.KEY)
        if (
            item
            and not item.get("shadow")
            and item["phase"] in ("watch", "active")
            and item["phase"] != before.get(flow_lotto.KEY, {}).get("phase")
        ):
            records.append(item)
        for record in records:
            record["spxw"] = None
            try:
                stamp = datetime.fromisoformat(record.get("entry_at") or record["quote_at"])
            except (KeyError, TypeError, ValueError):
                continue
            if stamp.tzinfo is None:
                continue
            # Preserve the original SPY publication budget, including Discord delivery.
            deadline = min(stamp + MAX_SNAPSHOT_AGE, now.replace(second=26, microsecond=0))
            elapsed = timedelta(seconds=monotonic() - started)
            if deadline - (now + elapsed) < timedelta(seconds=4):
                continue
            try:
                async with asyncio.timeout(1.3):
                    ref = await self.feed.spxw_reference(record["code"], now)
                if isinstance(ref, dict):
                    record["spxw"] = ref
            except Exception as exc:
                logger.warning("event=flow_spxw_failed error_type=%s", type(exc).__name__)

    async def _daily_radar(self, now: datetime) -> tuple[str, ...]:
        """Freeze the ranked names in the same session as their watches/receipts."""
        if type(self.feed) is not FlowQuotes:
            return ()
        today = now.date()
        if self._hot_day != today:
            async with self.database.session() as session:
                row = await session.get(FlowSession, (self.ids["guild_id"], today))
                saved = row.payload.get("hot_list") if row else None
            self._hot_day, self._hot_retry, self._hot = today, None, {}
            if isinstance(saved, dict) and isinstance(saved.get("symbols"), list):
                self._hot = saved
        current = extra_symbols(self._hot.get("symbols", ()))
        if len(current) == HOT_LIMIT or (self._hot_retry and now < self._hot_retry):
            return current
        self._hot_retry = now + timedelta(minutes=5)
        ranked = await self.feed.hot_stocks(now)
        symbols = extra_symbols((*current, *ranked))
        if symbols != current:
            self._hot = dict(source=HOT_SOURCE, asof=now.isoformat(), symbols=list(symbols))
            logger.info("event=flow_ranking_ready count=%d", len(symbols))
        elif not symbols:
            logger.warning("event=flow_ranking_empty retry_minutes=5")
        return symbols

    async def tick(self, now: datetime):
        today = now.date()
        if self.premarket:
            self.premarket.schedule(now)
        if self.spy_close:
            self.spy_close.schedule_review(now)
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
        if self.finished == today:
            if type(self.feed) is FlowQuotes:
                await self._after_close(now)
            return
        if now.time() < time(9, 31) or not self.calendar.is_trading_day(today):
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
            if type(self.feed) is FlowQuotes:
                await self._after_close(now)
            return
        if now.second < 4 or self.last == minute:
            return
        started = monotonic()
        with session_symbols(await self._daily_radar(now)):
            await self._open_tick(now, close, started)

    async def _open_tick(self, now: datetime, close: datetime, started: float):
        today, minute = now.date(), now.replace(second=0, microsecond=0)
        bars = await self.feed.bars(now)
        async with self.database.session() as session:
            identity = (self.ids["guild_id"], today)
            row = await session.get(FlowSession, identity, with_for_update=True)
            if row is None:
                row = FlowSession(guild_id=identity[0], session_date=today, payload={})
                session.add(row)
            state = deepcopy(row.payload)
            if self._hot:
                state["hot_list"] = self._hot
            poll = await self._advance_plans(state, bars, now, close, started=started)
            channel_etfs = self.etf_enabled and self._channel_trend(state) is not None
            if channel_etfs and now >= close - timedelta(minutes=15):
                try:
                    await flow_lotto.advance_lotto(
                        state,
                        bars,
                        poll or PollQuotes(self.feed),
                        now,
                        close,
                        shadow=self.multi_only,
                    )
                except Exception as exc:
                    logger.warning("event=flow_spy_lotto_failed error_type=%s", type(exc).__name__)
            if channel_etfs:
                await self._compare_spy(row.payload, state, now, started)
            row.payload = state
            await session.commit()
        retry = not all(bars.get(s) for s in live_symbols()) and now.second < PARTIAL_AT
        if channel_etfs and now.second < 20 and minute == close - timedelta(minutes=15):
            retry = retry or flow_lotto.KEY not in state
        pending = (channel_etfs and flow_lotto.needs_poll(state)) or any(
            needs_quotes(t)
            for book in (state, self._channel_trend(state) or {})
            for t in book.get("trades", [])
        )
        try:
            await self.publish(today, bars, now, dashboard=not retry, started=started, poll=poll)
        finally:
            # An unrelated radar delivery failure must not freeze the SPY estimate.
            if self.spy_close and not retry:
                prior = getattr(self.feed, "prior_bars", {}).get("SPY")
                prior_close = None
                if prior and prior[-1].ts == self.calendar.session_close(previous_session(today)):
                    prior_close = prior[-1].close
                self.spy_close.schedule(
                    tuple(bars.get("SPY", ())), now, close, state.get("spy_close", {}), prior_close
                )
        # Low priority. Production decisions and channel delivery always run first.
        if (
            type(self.feed) is FlowQuotes
            and not retry
            and (self._sample is None or self._sample.done())
        ):
            self._sample = asyncio.create_task(self.feed.sample_shadow(datetime.now(ET)))
        if not (retry or pending):
            self.last = minute

    async def settle(self, day: date):
        async with self.database.session() as session:
            row = await session.get(FlowSession, (self.ids["guild_id"], day), with_for_update=True)
            if not row or not self._needs_close(row.payload):
                return
            state = deepcopy(row.payload)
            finish(state)
            flow_lotto.finish_lotto(state)
            if trend := self._channel_trend(state):
                finish(trend)
            row.payload = state
            await session.commit()
        with session_symbols(state.get("hot_list", {}).get("symbols", [])):
            await self.publish(day, {}, datetime.now(ET), dashboard=False)

    async def _before_flow_card(self, guild, trade, action):
        bridge = getattr(self, "personal_flow", None)
        if bridge is None or trade.get("entry_rule") not in MULTI_RULES:
            return

        def check():
            if (
                not self.bot.is_ready()
                or guild.unavailable
                or guild.id != bridge.service.guild_id
                or guild.owner_id != bridge.service.owner_user_id
            ):
                raise PermissionError("Owner unavailable")
            private_channel(guild, self.ids, "moomoo_trading", "💹・交易控制", require_files=False)
            private_channel(
                guild, self.ids, "one_k_challenge", "💰・真实账户记录", require_files=False
            )
            private_room(guild, self.ids, TRACKER)

        try:
            result = await bridge.prepare(trade, action, private_access=check)
            logger.info("event=flow_execution_checked result=%s", result)
        except Exception as exc:
            # A private failure must not leak to the strategy card or suppress its delivery.
            reason = getattr(exc, "code", type(exc).__name__)
            logger.warning("event=flow_execution_skipped reason=%s", reason)
            if reason not in {
                "FLOW_NO_ENTRY", "FLOW_LEVEL_ONLY", "FLOW_FUNDS_INSUFFICIENT",
                "FLOW_BROKER_FUNDS_REJECTED",
            }:
                try:
                    await bridge.report(trade, action, reason)
                except Exception:
                    logger.warning("event=flow_execution_report_failed")

    async def publish(self, day, bars, now, *, dashboard, started=None, poll=None):
        guild = self.bot.get_guild(self.ids["guild_id"])
        if not guild:
            raise RuntimeError("FLOW guild unavailable")
        async with self.database.session() as session:
            row = await session.get(FlowSession, (guild.id, day), with_for_update=True)
            state = deepcopy(row.payload)
            receipts = state.setdefault("receipts", {})
            trend = self._channel_trend(state)
            failures = set()
            pairs = _shared_entries(state, trend)
            paired_trend = {j: i for i, j in pairs.items()}

            async def send(key, marker, card, image=None, slot=None, *, silent=False, book=state):
                # Two plans may post to the same room with the same marker.
                sent = book.setdefault("receipts", {})
                strategy = TREND.key if book is trend else ACTIVE.key
                if marker.startswith("etf_"):
                    strategy = "etf"
                if marker in (flow_lotto.KEY, flow_lotto.CONFIRM_KEY):
                    strategy = "lotto"
                existing = sent.get(marker)
                if existing == "deleted" or (
                    existing and (slot is None or sent.get(marker + "_slot") == slot)
                ):
                    return
                try:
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
                        failures.add(strategy)
                except Exception as exc:
                    failures.add(strategy)
                    logger.warning(
                        "event=flow_delivery_failed room=%s strategy=%s error_type=%s",
                        key,
                        strategy,
                        type(exc).__name__,
                    )

            async def publish_trades(book):
                sent = book.setdefault("receipts", {})
                render = trend_trade_card if book is trend else trade_card
                for i, trade in enumerate(book["trades"]):
                    if (
                        trade.get("missed_entry")
                        or trade.get("opening_shadow")
                        or trade.get("etf_shadow")
                    ):
                        continue
                    shared = False
                    if book is trend and i in paired_trend:
                        # Reuse the message ID for both ledgers. Distinct exit triggers
                        # still get their own card.
                        primary = paired_trend[i]
                        original = state["trades"][primary]
                        if original.get("missed_entry"):
                            trade["missed_entry"] = True
                            continue
                        entry_id = receipts.get(f"entry{primary}")
                        if entry_id is None:
                            failures.add(TREND.key)
                            continue
                        sent[f"entry{i}"] = entry_id
                        if original.get("entry_channel_id"):
                            trade["entry_channel_id"] = original["entry_channel_id"]
                        for n in range(len(trade.get("plan", {}).get("events", []))):
                            marker = f"plan{primary}_{n}"
                            if marker in receipts:
                                sent[f"plan{i}_{n}"] = receipts[marker]
                        if "reason" not in trade:
                            continue
                        if _same_exit(original, trade):
                            for suffix in ("", "_slot"):
                                source = f"exit{primary}{suffix}"
                                if source in receipts:
                                    sent[f"exit{i}{suffix}"] = receipts[source]
                            if f"exit{i}" not in sent or ACTIVE.key in failures:
                                failures.add(TREND.key)
                            continue
                    elif book is state and i in pairs:
                        other = trend["trades"][pairs[i]]
                        shared = "reason" not in trade or _same_exit(trade, other)
                    symbol = trade["symbol"]
                    key = option_room(symbol)
                    signal = restore_signal(trade)
                    marker = f"entry{i}"
                    personal = (
                        book is trend
                        and trade.get("entry_rule") in MULTI_RULES
                        and getattr(self, "personal_flow", None) is not None
                    )
                    deadline = signal.ts + timedelta(minutes=1)
                    retest = trade.get("entry_rule") == flow_retest.RULE
                    confirmed = retest or trade.get("entry_rule") in MULTI_RULES
                    if confirmed:
                        deadline = min(
                            signal.ts + timedelta(seconds=26),
                            datetime.fromisoformat(trade["entry_at"]) + MAX_SNAPSHOT_AGE,
                        )
                    elapsed = monotonic() - started if started is not None else 0
                    if marker not in sent and (
                        "reason" in trade or now + timedelta(seconds=elapsed) >= deadline
                    ):
                        # Look for a lost channel receipt after a crash. Never send a stale entry
                        # or follow an unseen signal with an orphan exit or a claimed win.
                        if book is trend or shared or retest:
                            channel = private_room(guild, self.ids, key)
                            matched = await find_delivery(channel, render(trade, shared=shared))
                            if matched:
                                sent[marker] = matched.id
                                if channel_id := self.ids.get("channels", {}).get(key):
                                    trade["entry_channel_id"] = channel_id
                        if marker not in sent:
                            if personal and await self.personal_flow.has_live_entry(trade):
                                # Preserve quote/risk tracking, never publish an orphan exit.
                                sent[marker] = "undelivered"
                            else:
                                trade["missed_entry"] = True
                                continue
                    for n, event in enumerate(trade.get("plan", {}).get("events", [])):
                        event_key = f"plan{i}_{n}"
                        if event_key in sent:
                            continue
                        stamp = datetime.fromisoformat(event["at"])
                        if "reason" in trade or now - stamp >= timedelta(minutes=1):
                            sent[event_key] = "expired"
                            continue
                        if personal and (
                            event.get("qty", 0) > 0 or event["action"] in {"TP1", "TP2"}
                        ):
                            await self._before_flow_card(guild, trade, event["action"])
                        if sent.get(marker) == "undelivered":
                            sent[event_key] = "undelivered"
                            continue
                        await send(
                            key,
                            event_key,
                            plan_card(trade, event, trend=book is trend, shared=shared),
                            book=book,
                        )
                    if "reason" in trade:
                        settled = "exit_at" in trade or trade.get("unpriced", False)
                        if personal and settled and sent.get(f"exit{i}_slot") != 1:
                            await self._before_flow_card(guild, trade, "EXIT")
                        if sent.get(marker) == "undelivered":
                            sent[f"exit{i}_slot"] = int(settled)
                            continue
                        await send(
                            key,
                            f"exit{i}",
                            render(trade, closed=True, shared=shared),
                            slot=int(settled),
                            book=book,
                        )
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
                        card = render(trade, shared=shared)
                        channel_id = self.ids.get("channels", {}).get(key)
                        tracker_id = receipts.get(TRACKER)
                        if channel_id and isinstance(tracker_id, int):
                            card.url = (
                                f"https://discord.com/channels/{guild.id}/{channel_id}/{tracker_id}"
                            )
                        if confirmed:
                            elapsed = monotonic() - started if started is not None else 0
                            if now + timedelta(seconds=elapsed) >= deadline:
                                if personal and await self.personal_flow.has_live_entry(trade):
                                    sent[marker] = "undelivered"
                                else:
                                    trade["missed_entry"] = True
                                continue
                        if personal:
                            await self._before_flow_card(guild, trade, "ENTRY")
                        await send(key, marker, card, image, book=book)
                        if channel_id and isinstance(sent.get(marker), int):
                            trade["entry_channel_id"] = channel_id

            await publish_trades(state)
            if trend:
                try:
                    await publish_trades(trend)
                    if trend.get("finished") and TREND.key not in failures:
                        card = trend_daily_card(day, trend, watch=state.get("etf_watch"))
                        await send(TRACKER, "daily", card, book=trend)
                except Exception as exc:
                    failures.add(TREND.key)
                    logger.warning(
                        "event=flow_trend_delivery_failed error_type=%s", type(exc).__name__
                    )

            def clock():
                elapsed = monotonic() - started if started is not None else 0
                return now + timedelta(seconds=elapsed)

            # Acknowledge a confirmation only after the actual entry receipt.
            # The former strategies run afterwards, reusing books from the same poll.
            if self.etf_enabled and trend:

                async def recover_lotto(card):
                    return await find_delivery(private_room(guild, self.ids, TRACKER), card)

                try:
                    await publish_lotto(state, send, clock(), recover=recover_lotto)
                except Exception as exc:
                    failures.add("lotto")
                    logger.warning(
                        "event=flow_lotto_delivery_failed error_type=%s", type(exc).__name__
                    )

                try:
                    deadline = now.replace(second=26, microsecond=0)
                    watch = state.get("etf_watch", {})
                    live = bool(watch.get("live_since"))
                    close = self.calendar.session_close(day).astimezone(ET)
                    if live:
                        reconcile_entries(state)
                    elif poll and not state.get("finished") and clock() < deadline:
                        # Legacy observation snapshots cannot generate an official trade.
                        await advance_etf(state, bars, poll, self.targets, now, close)
                    await publish_etf(state, send, clock)
                    if live and poll and not state.get("finished") and clock() < deadline:
                        await sample_delivered(state, poll, now)
                        for plan, book in ((ACTIVE, state), (TREND, trend)):
                            if clock() >= deadline:
                                break
                            try:
                                async with asyncio.timeout(3):
                                    await scan_entries(
                                        book,
                                        bars,
                                        poll,
                                        now,
                                        close,
                                        plan=plan,
                                        targets=self.targets,
                                        opening=self._opening_context(bars, now),
                                        etf_shadow=True,
                                    )
                            except Exception as exc:
                                logger.warning(
                                    "event=flow_etf_control_failed strategy=%s error_type=%s",
                                    plan.key,
                                    type(exc).__name__,
                                )
                    if live and state.get("finished"):
                        watch["review"] = etf_review(state)
                except Exception as exc:
                    logger.warning("event=flow_etf_failed error_type=%s", type(exc).__name__)

            try:
                await publish_retests(state, trend, send, clock)
            except Exception as exc:
                failures.add("retests")
                logger.warning("event=flow_retests_failed error_type=%s", type(exc).__name__)

            if state.get("finished"):
                if receipts.get(TRACKER) and receipts.get(TRACKER) != "deleted":
                    await send(
                        TRACKER,
                        TRACKER,
                        tracking_card(day, state, {}, now, self.ids),
                        slot="closed",
                    )
                if ACTIVE.key not in failures and self._opening_daily(state):
                    await send(TRACKER, "daily", daily_card(day, state))
            elif dashboard:
                slot = now.hour * 60 + now.minute
                if receipts.get(TRACKER) != "deleted" and receipts.get(TRACKER + "_slot") != slot:
                    await send(
                        TRACKER, TRACKER, tracking_card(day, state, bars, now, self.ids), slot=slot
                    )
                for fn, interval in (
                    (flow_cards.market, 5),
                    (flow_cards.radar, 1),
                ):
                    key = "flow_" + fn.__name__
                    slot = (now.hour * 60 + now.minute) // interval
                    if key == "flow_market":
                        # Refresh the existing dashboard on an intraday universe change.
                        slot = f"{','.join(ACTIVE_ETFS)}:{slot}"
                    if receipts.get(key) != "deleted" and receipts.get(key + "_slot") != slot:
                        card = fn(bars, now)
                        await send(key, key, card, slot=slot)

                if self.opening_enabled:
                    try:
                        await self._opening_board(state, guild, now)
                    except Exception as exc:
                        # Retry from fresh data. The board never blocks entry/exit receipts.
                        failures.add("opening")
                        logger.warning(
                            "event=flow_opening_delivery_failed error_type=%s", type(exc).__name__
                        )

            # Preserve the W1 dispatch order and keep observations out of every trade ledger.
            if dashboard or state.get("finished"):
                try:
                    state["watch"] = await asyncio.to_thread(
                        observe_watch, state, bars, now, live_equities()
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
                        if event.symbol not in live_equities():
                            continue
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
