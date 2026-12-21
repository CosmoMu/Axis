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
from app.services import spy_close_review
from app.services.flow_strategy import Bar, _close
from app.services.spy_close import INTERVAL, Estimate, cycle
from app.services.spy_close_models import MODELS, VERSION, forecasts
from app.services.spy_close_score import CHECKS
from app.services.spy_direction import Direction, forecast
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
    direction: Direction | None = None,
) -> discord.Embed:
    title = f"{spy_close_delivery.TITLE_PREFIX}{updated:%Y-%m-%d}"
    top = f"**更新于 {updated:%H:%M:%S} ET**　·　收盘 {close:%H:%M} ET"
    outlook = ""
    if direction:
        outlook = (
            f"**未来 5 分钟 · {direction.bias}**　{direction.asof:%H:%M}–{direction.until:%H:%M} ET"
            "（实验）\n"
        )
    if snapshot is None or result is None:
        if direction:
            return discord.Embed(
                title=title,
                color=0xEAC27B,
                description=f"{top}\n\n{outlook}期权数据不足，本轮暂停 GEX 和收盘估计。",
            ).set_footer(text="AXIS · 每 5 分钟 · 方向仅依据 SPY 分钟线")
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
            f"{top}\n\n{outlook}"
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


def _summary(report: dict, now: datetime) -> str:
    end = _close(now.date())
    lines = [f"**实际收盘 ${report['actual']:.2f}** · {now:%H:%M} ET 核对"]
    for minutes in (*CHECKS, 5):
        key = (end - timedelta(minutes=minutes)).strftime("%H:%M")
        row = report["published"].get(key)
        if row:
            lines.append(f"{key} 估计 ${row['center']:.2f} · 相差 ${abs(row['error']):.2f}")
    return "\n".join(lines)


class SpyCloseBoard:
    def __init__(self, bot: discord.Client, database: Database, ids: dict, quotes: SpyCloseQuotes):
        self.bot, self.db, self.ids, self.quotes = bot, database, ids, quotes
        self._lock = asyncio.Lock()
        self._update: asyncio.Task | None = None
        self._move: asyncio.Task | None = None
        self._review: asyncio.Task | None = None
        self._review_phase = None
        self._review_retry: datetime | None = None
        self._dirty = False
        self._last: datetime | None = None
        self._attempt: datetime | None = None

    def _channel(self):
        guild = self.bot.get_guild(self.ids["guild_id"])
        return private_room(guild, self.ids, "flow_market")

    def schedule(
        self,
        bars: tuple[Bar, ...],
        now: datetime,
        close: datetime,
        saved: dict,
        prior_close: float | None = None,
    ):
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
        previous = {}
        if saved.get("slot") == (slot - INTERVAL).isoformat():
            previous = saved.get("latest", {})
        self._update = asyncio.create_task(
            self._refresh(bars, stamp, slot, close, previous, prior_close, saved.get("choice"))
        )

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

    async def _save(self, day: date, message_id: int, slot=None, observation=None, choice=None):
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
                if choice:
                    board["choice"] = choice
                # Cumulative volume is only needed for the next adjacent snapshot.
                board.setdefault("history", {})[slot.strftime("%H:%M")] = {
                    k: v for k, v in observation.items() if k != "volumes"
                }
            row.payload = state
            await session.commit()

    async def _refresh(self, bars, stamp, slot, close, previous, prior_close, choice):
        try:
            self._channel()
            if cycle(_now(), close) != slot:
                return
            image, result, snapshot, direction = None, None, None, None
            price_only = False
            try:
                if not bars or bars[-1].ts != stamp:
                    raise ValueError("Missing SPY minute")
                async with asyncio.timeout(20):
                    snapshot = await self.quotes.fetch(stamp, bars[-1].close)
                volumes = self.quotes.volumes(snapshot)
                batch = forecasts(bars, snapshot, close, prior_close, volumes, previous)
                if (
                    not choice
                    or choice.get("model") not in MODELS
                    or choice.get("version") != VERSION
                ):
                    choice = await spy_close_review.decision(
                        self.db, self.ids["guild_id"], slot.date()
                    )
                    choice["version"] = VERSION
                result = batch.estimates[choice["model"]]
            except Exception as exc:
                code = exc.code if isinstance(exc, SpyCloseDataError) else type(exc).__name__
                # These two failures occur after spot freshness has been verified.
                price_only = code in {"SPY_0DTE_COVERAGE_INSUFFICIENT", "SPY_0DTE_EXPOSURE_INVALID"}
                log.warning("event=spy_close_unavailable code=%s", code)
            if result or price_only:
                try:
                    direction = forecast(bars, stamp, close)
                except Exception as exc:
                    log.warning("event=spy_direction_failed error_type=%s", type(exc).__name__)
                try:
                    if result:
                        image = await asyncio.to_thread(
                            spy_close_chart.render,
                            snapshot,
                            result.center,
                            result.lower,
                            result.upper,
                            direction,
                        )
                    elif direction:
                        image = await asyncio.to_thread(
                            spy_close_chart.render_direction, direction, bars[-1].close
                        )
                except Exception as exc:
                    log.warning("event=spy_close_chart_failed error_type=%s", type(exc).__name__)
            async with self._lock:
                updated = _now()
                if cycle(updated, close) != slot or updated - stamp >= timedelta(seconds=90):
                    return
                card = _card(updated, close, snapshot, result, previous.get("center"), direction)
                message_id = await spy_close_delivery.upsert(self._channel(), card, image)
                observation = {"updated": updated.isoformat(), "delivered": _now().isoformat()}
                if direction:
                    observation["direction_5m"] = {
                        "asof": direction.asof.isoformat(),
                        "until": direction.until.isoformat(),
                        "bias": direction.bias,
                        "reference": bars[-1].close,
                        "low": direction.low,
                        "high": direction.high,
                    }
                if result:
                    observation.update(
                        center=result.center,
                        lower=result.lower,
                        upper=result.upper,
                        spot=snapshot.spot,
                        net_gex=snapshot.net_gex,
                        asof=stamp.isoformat(),
                        strikes=len(snapshot.by_strike),
                        model=choice["model"],
                        version=VERSION,
                        centers={key: value.center for key, value in batch.estimates.items()},
                        volumes=volumes,
                        **batch.inputs,
                    )
                await self._save(
                    slot.date(), message_id, slot, observation, choice if result else None
                )
                self._last = slot
                log.info(
                    "event=spy_close_updated slot=%s data=%s", slot.strftime("%H:%M"), bool(result)
                )
        except Exception as exc:
            log.warning("event=spy_close_failed error_type=%s", type(exc).__name__)

    def schedule_review(self, now: datetime):
        # Run even when FLOW has already finished or slept through yesterday's close.
        end = _close(now.date())
        phase = (now.date(), bool(end and now >= end + timedelta(minutes=5)))
        if self._review and not self._review.done():
            return
        if phase == self._review_phase and (not self._review_retry or now < self._review_retry):
            return
        self._review_phase = phase
        self._review_retry = now + timedelta(minutes=5)
        self._review = asyncio.create_task(self._settle(now))

    async def _settle(self, now: datetime):
        try:
            guild = self.ids["guild_id"]
            missing, report = await spy_close_review.reconcile(
                self.db, guild, self.quotes.host, self.quotes.port, now
            )
            if report and _now().date() == now.date():
                async with self._lock:
                    await spy_close_delivery.annotate(
                        self._channel(), now.date(), _summary(report, now)
                    )
                    await spy_close_review.mark_posted(self.db, guild, now.date())
                log.info("event=spy_close_review_done count=%d", report["observations"])
            if not missing:
                self._review_retry = None
            else:
                log.warning("event=spy_close_label_pending")
        except Exception as exc:
            log.warning("event=spy_close_review_failed error_type=%s", type(exc).__name__)

    async def close(self):
        jobs = [t for t in (self._update, self._move, self._review) if t]
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
