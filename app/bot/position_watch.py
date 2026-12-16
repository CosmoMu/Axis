"""Opt-in, private price alerts for a single open long call in the account mirror."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import NamedTemporaryFile

import discord

from app.bot.flow_delivery import private_channel
from app.bot.moomoo_activity_cards import (
    GREEN,
    OPTION_CODE,
    RED,
    _instrument,
    _number,
    _signed_money,
    _signed_percent,
)
from app.integrations.moomoo_activity import ActivityPosition, ActivitySnapshot
from app.integrations.position_quotes import read_quote
from app.services.trading_calendar import ET, TradingCalendarService

logger = logging.getLogger(__name__)


def evaluate(
    watch: dict,
    position: ActivityPosition,
    *,
    spot: Decimal,
    bid: Decimal | None,
    close: Decimal | None,
    now: datetime,
) -> list[str]:
    """One notification per condition per session. Never substitute spot for a closed bar."""
    day = now.astimezone(ET).date().isoformat()
    if watch.get("session") != day:
        watch.update(session=day, sent=[])
    alerts = []

    def add(label: str, level: Decimal) -> None:
        event = f"{label} ${_number(level)}"
        if event not in watch["sent"]:
            watch["sent"].append(event)
            alerts.append(event)

    if close is not None:
        if watch.get("close"):
            previous = Decimal(watch["close"])
            for raw in watch["lower"]:
                level = Decimal(raw)
                if previous >= level > close:
                    add("正股跌破", level)
                elif previous < level <= close and watch.get("recovery"):
                    add("正股收回", level)
            for raw in watch["upper"]:
                level = Decimal(raw)
                if previous <= level < close:
                    add("正股突破", level)
        watch["close"] = str(close)
    cost = position.average_cost
    if cost is not None and Decimal(watch.get("cost", "0")) != cost:
        watch["cost"] = str(cost)
        watch.pop("bid", None)
    if bid is not None and cost:
        if watch.get("bid"):
            last = Decimal(watch["bid"])
            if last < cost <= bid:
                add("期权买一回到成本", cost)
            if watch.get("bid_floor"):
                floor = Decimal(watch["bid_floor"])
                if last > floor >= bid:
                    add("期权买一降至", floor)
        watch["bid"] = str(bid)
    return alerts


def _save(path: Path, watch: dict) -> None:
    with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as f:
        json.dump(watch, f, ensure_ascii=False)
    Path(f.name).replace(path)


def _card(
    position: ActivityPosition,
    alerts: list[str],
    now: datetime,
    spot: Decimal,
    bid: Decimal | None,
    close: Decimal | None,
    end: datetime,
) -> discord.Embed:
    label = _instrument(position.instrument_code)[0]
    risk = any("跌破" in a or "降至" in a for a in alerts)
    card = discord.Embed(title=label + " · 持仓提醒", colour=RED if risk else GREEN)
    card.description = "\n".join(f"**{a}**" for a in alerts)
    lines = [f"正股 ${spot:.2f}"]
    if close is not None and any(a.startswith("正股") for a in alerts):
        lines.append(f"{end:%H:%M} 五分钟收盘 ${_number(close)}")
    if bid is not None:
        lines.append(f"期权买一 ${bid:.2f}")
    card.description += "\n" + "　·　".join(lines)
    card.add_field(
        name=f"{_number(position.quantity)} 张 · 均价 {_number(position.average_cost, money=True)}",
        value=(
            f"标记 {_number(position.current_price, money=True)}　·　"
            f"浮动盈亏 {_signed_money(position.unrealized_pnl)}"
            f"（{_signed_percent(position.unrealized_pnl_ratio)}）"
        ),
        inline=False,
    )
    card.set_footer(text=f"AXIS · {now:%m/%d %H:%M} ET · 未计费用 · 仅提醒，不执行交易")
    return card


class PositionWatch:
    """Use the same broker snapshot as the fills, with no extra account reads."""

    def __init__(self, path: Path, ids: dict, host: str, port: int) -> None:
        self.path, self.ids, self.host, self.port = path, ids, host, port
        self.task: asyncio.Task | None = None
        self.ready = False

    def schedule(self, bot, snapshot: ActivitySnapshot, calendar: TradingCalendarService) -> None:
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._run(bot, snapshot, calendar))

    def cancel(self) -> None:
        if self.task:
            self.task.cancel()

    async def _run(self, bot, snapshot, calendar) -> None:
        try:
            if self.path.is_file():
                await self.tick(bot, snapshot, calendar, datetime.now(ET))
        except Exception as exc:
            logger.warning("event=position_watch_failed error_type=%s", type(exc).__name__)

    async def tick(self, bot, snapshot: ActivitySnapshot, calendar, now: datetime) -> None:
        if not timedelta(0) <= now - snapshot.observed_at <= timedelta(seconds=30):
            return
        original = self.path.read_bytes()
        watch = json.loads(original)
        if watch.get("stopped"):
            return
        code = watch["code"]
        contract = OPTION_CODE.fullmatch(code)
        if not contract or not code.startswith("US.") or contract[3] != "C":
            raise ValueError("Expected a US call")
        expiry = datetime.strptime(contract[2], "%y%m%d").date()
        if (
            self.ids["guild_id"] != watch["guild_id"]
            or self.ids["channels"]["one_k_challenge"] != watch["channel_id"]
            or len(snapshot.accounts) != 1
            or snapshot.accounts[0].account_ref != watch["account_ref"]
        ):
            raise PermissionError("Watch scope changed")
        positions = [
            p
            for p in snapshot.positions
            if p.account_ref == watch["account_ref"] and p.instrument_code == code
        ]
        if (
            now.date() > expiry
            or (now.date() == expiry and now >= calendar.session_close(expiry))
            or len(positions) != 1
            or positions[0].quantity <= 0
            or positions[0].strategy_type != "SINGLE"
            or positions[0].position_type == "LEG"
        ):
            _save(self.path, {"stopped": True})
            logger.info("event=position_watch_stopped")
            return
        position = positions[0]
        if not calendar.is_market_open(now) or not position.average_cost:
            return
        guild = bot.get_guild(watch["guild_id"])
        if guild is None:
            return
        channel = private_channel(
            guild, self.ids, "one_k_challenge", "💰・真实账户记录", require_files=False
        )
        end = now.replace(minute=now.minute // 5 * 5, second=0, microsecond=0)
        need_close = end.time() >= time(9, 35) and watch.get("end") != end.isoformat()
        spot, bid, close = await asyncio.to_thread(
            read_quote,
            self.host,
            self.port,
            code,
            end if need_close else None,
        )
        if datetime.now(ET) - snapshot.observed_at > timedelta(seconds=30):
            return
        if close is not None:
            watch["end"] = end.isoformat()
        alerts = evaluate(watch, position, spot=spot, bid=bid, close=close, now=now)
        if original != self.path.read_bytes():
            return
        if alerts:
            card = _card(position, alerts, now, spot, bid, close, end)
            # Recover from a Discord send whose local receipt was lost.
            async for msg in channel.history(limit=40):
                if (
                    msg.author.id != bot.user.id
                    or msg.created_at.astimezone(ET).date() != now.date()
                ):
                    continue
                if any(
                    e.title == card.title
                    and all(f"**{a}**" in (e.description or "") for a in alerts)
                    for e in msg.embeds
                ):
                    break
            else:
                channel = private_channel(
                    guild, self.ids, "one_k_challenge", "💰・真实账户记录", require_files=False
                )
                await channel.send(embed=card, allowed_mentions=discord.AllowedMentions.none())
                logger.info("event=position_watch_delivered count=%d", len(alerts))
        if original == self.path.read_bytes() and json.loads(original) != watch:
            _save(self.path, watch)
        if not self.ready:
            logger.info("event=position_watch_ready")
            self.ready = True
