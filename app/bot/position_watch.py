"""Private position alerts scoped to the real account mirror."""

from __future__ import annotations

import asyncio
import json
import logging
from copy import deepcopy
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
from app.bot.position_plans import card, sync_plan, targets
from app.integrations.moomoo_activity import ActivityPosition, ActivitySnapshot
from app.integrations.position_quotes import PositionQuote, read_positions, read_quote
from app.services.position_levels import levels
from app.services.trading_calendar import ET, TradingCalendarService

logger = logging.getLogger(__name__)


def evaluate(
    watch: dict,
    position: ActivityPosition,
    *,
    spot: Decimal | None,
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
    if bid is not None and cost is not None and Decimal(watch.get("cost", "0")) != cost:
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
        if (
            self.ids["guild_id"] != watch["guild_id"]
            or self.ids["channels"]["one_k_challenge"] != watch["channel_id"]
            or len(snapshot.accounts) != 1
            or snapshot.accounts[0].account_ref != watch["account_ref"]
        ):
            raise PermissionError("Watch scope changed")
        if watch.get("mode") == "auto":
            await self._automatic(bot, snapshot, calendar, now.astimezone(ET), watch, original)
            return
        code = watch["code"]
        contract = OPTION_CODE.fullmatch(code)
        if not contract or not code.startswith("US.") or contract[3] != "C":
            raise ValueError("Expected a US call")
        expiry = datetime.strptime(contract[2], "%y%m%d").date()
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

    async def _automatic(
        self, bot, snapshot: ActivitySnapshot, calendar, now: datetime, state: dict, original: bytes
    ) -> None:
        """Keep this instance armed through flat periods. No account calls outside reconcile."""
        if any(p.account_ref != state["account_ref"] for p in snapshot.positions):
            raise PermissionError("Unexpected account in snapshot")
        if state.get("observed") and snapshot.observed_at <= datetime.fromisoformat(
            state["observed"]
        ):
            return
        active = targets(snapshot, now, calendar)
        old = state.get("positions", {})
        plans = {
            code: sync_plan(old.get(code, {}), target, snapshot, now)
            for code, target in active.items()
        }

        def save() -> None:
            nonlocal original
            if self.path.read_bytes() != original:
                raise RuntimeError("Watch configuration changed")
            state["positions"] = plans
            _save(self.path, state)
            original = self.path.read_bytes()

        # Persist membership and cycle timestamps before any external requests.
        # A later retry must not mistake a prior cycle's Discord card for its own.
        if plans != old:
            state["observed"] = snapshot.observed_at.isoformat()
            save()
        if not self.ready or old.keys() != plans.keys():
            logger.info("event=position_watch_auto_ready count=%d", len(plans))
            self.ready = True
        if not plans or not calendar.is_market_open(now):
            return
        guild = bot.get_guild(state["guild_id"])
        if guild is None:
            return

        def room():
            return private_channel(
                guild, self.ids, "one_k_challenge", "💰・真实账户记录", require_files=False
            )

        room()
        end = now.replace(minute=now.minute // 5 * 5, second=0, microsecond=0)
        codes = tuple(dict.fromkeys(t.quote_code for t in active.values()))
        wanted = tuple(
            dict.fromkeys(
                t.quote_code
                for k, t in active.items()
                if end.time() >= time(9, 35) and plans[k].get("end") != end.isoformat()
            )
        )
        quotes = await asyncio.to_thread(read_positions, self.host, self.port, codes, wanted, end)

        def current():
            return (
                self.path.read_bytes() == original
                and timedelta(0) <= datetime.now(ET) - snapshot.observed_at <= timedelta(seconds=30)
                and datetime.now(ET) < end + timedelta(minutes=5)
            )

        # Isolate failures by instrument, including a Discord retry on just one contract.
        for code, target in active.items():
            if not current():
                return
            quote = quotes.get(target.quote_code, PositionQuote())
            plan = deepcopy(plans[code])
            try:
                await self._update(bot, room, current, target, plan, quote, end, now)
            except Exception as exc:
                logger.warning("event=position_watch_item_failed error_type=%s", type(exc).__name__)
            if plan != plans[code] and self.path.read_bytes() == original:
                plans[code] = plan
                state["observed"] = snapshot.observed_at.isoformat()
                save()

    async def _update(self, bot, room, current, target, plan, quote, end, now):
        close = None
        if quote.bars and quote.bars[-1].ts == end and plan.get("end") != end.isoformat():
            close = Decimal(str(quote.bars[-1].close))
            plan["end"] = end.isoformat()
            if not plan["upper"] and not plan["lower"]:
                plan["upper"], plan["lower"] = levels(quote.bars, close, target.strike)
                plan.pop("close", None)
        bid = quote.bid if target.long_option else None
        alerts = evaluate(plan, target.position, spot=quote.spot, bid=bid, close=close, now=now)
        # Keep the observed crossing even if Discord fails and prices reverse by next poll.
        if alerts:
            notice = card(target, plan, quote, alerts, now)
            plan.setdefault("pending", []).append(
                {"at": now.isoformat(), "embed": notice.to_dict()}
            )
        pending = plan.get("pending", [])
        signature = [
            plan["quantity"],
            str(target.position.average_cost),
            plan["upper"],
            plan["lower"],
        ]
        if plan.get("awaiting_bid") and bid is not None:
            plan.pop("display", None)
        refresh = plan.get("display") != signature
        if not refresh and not pending:
            return
        start = datetime.fromisoformat(plan["started"])
        history = []
        if pending or not plan.get("message_id"):
            async for msg in room().history(limit=60):
                if msg.author.id == bot.user.id and msg.created_at >= start:
                    history.append(msg)
        while pending:
            item = pending[0]
            notice = discord.Embed.from_dict(item["embed"])
            duplicate = any(
                e.title == notice.title and e.description == notice.description
                for msg in history
                for e in msg.embeds
            )
            if not duplicate and now - datetime.fromisoformat(item["at"]) <= timedelta(minutes=2):
                if not current():
                    raise TimeoutError
                await room().send(embed=notice, allowed_mentions=discord.AllowedMentions.none())
                logger.info("event=position_watch_alert_sent")
            pending.pop(0)
        plan.pop("pending", None)
        if refresh:
            preview = card(target, plan, quote, [], now)
            if not plan.get("message_id"):
                existing = next(
                    (m for m in history if any(e.title == preview.title for e in m.embeds)), None
                )
                if existing is not None:
                    plan["message_id"] = existing.id
                elif current():
                    msg = await room().send(
                        embed=preview, allowed_mentions=discord.AllowedMentions.none()
                    )
                    plan["message_id"] = msg.id
                    logger.info("event=position_watch_plan_sent")
                else:
                    raise TimeoutError
            elif current():
                try:
                    msg = await room().fetch_message(plan["message_id"])
                    if not current():
                        raise TimeoutError
                    if msg.author.id == bot.user.id and any(
                        e.title == preview.title for e in msg.embeds
                    ):
                        room()
                        await msg.edit(
                            embed=preview, allowed_mentions=discord.AllowedMentions.none()
                        )
                except discord.NotFound:
                    # A manually deleted overview must not disable crossing notifications.
                    pass
            else:
                raise TimeoutError
            plan["display"] = signature
            plan["awaiting_bid"] = target.long_option and bid is None
