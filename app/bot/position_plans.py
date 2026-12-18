"""Per-position alert plans. No trading commands, orders, or account credentials."""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, time
from decimal import ROUND_HALF_UP, Decimal

import discord

from app.bot.moomoo_activity_cards import (
    CALENDAR_CODE,
    GREEN,
    MULTI_STRIKE_CODE,
    NEUTRAL,
    OPTION_CODE,
    RED,
    _number,
    _position_instrument,
    _signed_money,
    _signed_percent,
)
from app.integrations.moomoo_activity import ActivityPosition, ActivitySnapshot
from app.integrations.moomoo_market_data import _moomoo_underlying_code
from app.integrations.position_quotes import SPXW_REFERENCE, PositionQuote
from app.services.trading_calendar import TradingCalendarService

_CENT = Decimal("0.01")


@dataclass(frozen=True)
class Target:
    position: ActivityPosition
    quote_code: str
    unit: str
    strike: Decimal | None = None
    put: bool = False
    spy_proxy: bool = False

    @property
    def label(self) -> str:
        name, strategy = _position_instrument(
            dict(code=self.position.instrument_code, strategy_type=self.position.strategy_type)
        )
        return f"{name} · {strategy}" if strategy else name

    @property
    def long_option(self) -> bool:
        return self.unit == "张" and self.position.quantity > 0

    @property
    def underlying(self) -> str:
        if self.spy_proxy:
            return "SPY"
        match = OPTION_CODE.fullmatch(self.quote_code)
        index = self.quote_code == "US..SPX" or (match and match[1] in ("SPX", "SPXW"))
        return "指数" if index else "正股"


def targets(
    snapshot: ActivitySnapshot, now: datetime, calendar: TradingCalendarService
) -> dict[str, Target]:
    """Only watch unique broker positions, never interpret combo legs as outright options."""
    rows = [
        p
        for p in snapshot.positions
        if p.quantity and p.position_type != "LEG" and p.instrument_code.startswith("US.")
    ]
    counts = Counter(p.instrument_code for p in rows)
    result = {}
    for p in rows:
        code = p.instrument_code
        if counts[code] != 1:
            continue
        combo = MULTI_STRIKE_CODE.fullmatch(code) or CALENDAR_CODE.fullmatch(code)
        option = OPTION_CODE.fullmatch(code)
        match = combo or option
        if match:
            try:
                expiry = datetime.strptime(match[2], "%y%m%d").date()
            except ValueError:
                continue
            if expiry < now.date() or (
                expiry == now.date()
                and (not calendar.is_trading_day(expiry) or now >= calendar.session_close(expiry))
            ):
                continue
            proxy = match[1] == "SPXW"
            if combo:
                reference = SPXW_REFERENCE if proxy else _moomoo_underlying_code(match[1])
                result[code] = Target(p, reference, "组", spy_proxy=proxy)
            elif p.strategy_type == "SINGLE" and p.position_type != "COMBINED":
                # A strike denominated in SPX points must never become an ETF price level.
                strike = None if proxy else Decimal(match[4]) / 1000
                result[code] = Target(p, code, "张", strike, match[3] == "P", spy_proxy=proxy)
        elif p.strategy_type == "SINGLE" and re.fullmatch(r"US\.[A-Z][A-Z0-9.-]{0,9}", code):
            result[code] = Target(p, code, "股")
    return result


def _cycle(
    previous: dict, p: ActivityPosition, snapshot: ActivitySnapshot
) -> tuple[bool, list[str]]:
    """Detect a flat-and-reopen between polls only when actual fills reconcile to quantity."""
    fills = {
        hashlib.sha256(f.broker_fill_id.encode()).hexdigest()[:24]: f
        for f in snapshot.fills
        if f.account_ref == p.account_ref and f.instrument_code == p.instrument_code
    }
    keys = sorted(fills)
    if not previous:
        return True, keys
    qty = Decimal(previous["quantity"])
    if qty * p.quantity < 0:
        return True, keys
    if "fills" not in previous:
        return False, keys
    known = set(previous["fills"])
    keys = sorted(known.union(fills))
    crossed = False
    new = [f for key, f in fills.items() if key not in known]
    for f in sorted(new, key=lambda f: f.executed_at):
        if not f.side.startswith(("BUY", "SELL")):
            return False, keys
        qty += f.quantity if f.side.startswith("BUY") else -f.quantity
        if qty * p.quantity <= 0:
            crossed = True
    return crossed and qty == p.quantity, keys


def sync_plan(previous: dict, target: Target, snapshot: ActivitySnapshot, now: datetime) -> dict:
    """Daily levels stay fixed. A fill can change the bid reference without a fake crossing."""
    p = target.position
    day = now.date().isoformat()
    if previous.get("session") != day:
        previous = {}
    reset, fills = _cycle(previous, p, snapshot)
    if reset:
        plan = dict(
            session=day, started=now.isoformat(), upper=[], lower=[], recovery=True, sent=[]
        )
    else:
        plan = dict(previous)
    if target.spy_proxy and plan.get("level_source") != SPXW_REFERENCE:
        # Rebase only the chart. Keep the original Discord receipt, holding cycle and bid history.
        for key in ("close", "end", "display", "pending"):
            plan.pop(key, None)
        plan.update(level_source=SPXW_REFERENCE, upper=[], lower=[])
        plan["sent"] = [event for event in plan["sent"] if event.startswith("期权买一")]
    if plan.get("quantity") != str(p.quantity):
        plan.pop("pending", None)
    plan.update(quantity=str(p.quantity), fills=fills)
    cost = p.average_cost if target.long_option else None
    if cost != (Decimal(plan["cost"]) if plan.get("cost") else None):
        for key in ("cost", "bid", "bid_floor", "pending"):
            plan.pop(key, None)
        if cost and cost > 0:
            floor = (cost * Decimal("0.70")).quantize(_CENT, ROUND_HALF_UP)
            plan["cost"] = str(cost)
            if 0 < floor < cost:
                plan["bid_floor"] = str(floor)
    return plan


def _money(value: Decimal | None) -> str:
    return _number(value, money=True)


def card(
    target: Target, plan: dict, quote: PositionQuote, alerts: list[str], now: datetime
) -> discord.Embed:
    p = target.position
    unit = target.unit
    down = any("跌破" in a for a in alerts)
    up = any("突破" in a or "收回" in a for a in alerts)
    bearish = target.put != (p.quantity < 0)
    risk = any("降至" in a for a in alerts) or (unit != "组" and (up if bearish else down))
    color = RED if risk else GREEN if alerts and unit != "组" else NEUTRAL
    title = f"{target.label} · {'持仓提醒' if alerts else '持仓关键位'}"
    embed = discord.Embed(title=title, colour=color)
    prefix = "SPY " if target.spy_proxy else target.underlying
    lines = [f"**{label.replace('正股', prefix)}**" for label in alerts]
    if target.spy_proxy:
        lines.append("SPY 走势参考 · 持仓仍为 SPXW")
    lines.append(f"**{_number(p.quantity)} {unit} · 均价 {_money(p.average_cost)}**")
    marks = []
    if quote.spot is not None:
        marks.append(f"{target.underlying} ${quote.spot:.2f}")
    if target.long_option and quote.bid is not None:
        marks.append(f"期权买一 {_money(quote.bid)}")
    if marks:
        lines.append("　·　".join(marks))
    if plan.get("end") and plan.get("close"):
        end = datetime.fromisoformat(plan["end"])
        symbol = "SPY " if target.spy_proxy else ""
        lines.append(f"{end:%H:%M} {symbol}五分钟收盘 ${Decimal(plan['close']):.2f}")
    embed.description = "\n".join(lines)
    if alerts:
        embed.add_field(
            name="持仓快照",
            value=(
                f"标记 {_money(p.current_price)}　·　浮动盈亏 {_signed_money(p.unrealized_pnl)}"
                f"（{_signed_percent(p.unrealized_pnl_ratio)}）"
            ),
            inline=False,
        )
    else:
        for key, label in (
            ("upper", "上方 · 5 分钟收盘突破"),
            ("lower", "下方 · 5 分钟收盘跌破或收回"),
        ):
            if plan[key]:
                embed.add_field(
                    name=f"SPY {label}" if target.spy_proxy else label,
                    value=" → ".join(f"**${v}**" for v in plan[key]),
                    inline=False,
                )
        if not plan["upper"] and not plan["lower"]:
            hint = "等待首根 5 分钟线收盘" if now.time() < time(9, 35) else "暂缺有效点位，自动重试"
            embed.add_field(name=f"{target.underlying}关键位", value=hint, inline=False)
        if target.long_option and plan.get("cost"):
            text = f"从下方回到 **{_money(p.average_cost)}** 成本"
            if plan.get("bid_floor"):
                text += f" · 降至 **${plan['bid_floor']}**（约 −30%）"
            if quote.bid is None:
                text += "\n等待有效买一报价"
            elif plan.get("bid_floor") and quote.bid <= Decimal(plan["bid_floor"]):
                text += "\n当前买一已在风险位或以下"
            name = "SPXW 期权买一 · 独立提醒" if target.spy_proxy else "期权买一 · 独立提醒"
            embed.add_field(name=name, value=text, inline=False)
        elif unit == "组":
            embed.add_field(
                name="组合持仓", value="只跟踪标的关键位，组合按整体显示。", inline=False
            )
    embed.set_footer(text=f"AXIS · {now:%m/%d %H:%M:%S} ET · 仅提醒，不下单")
    return embed
