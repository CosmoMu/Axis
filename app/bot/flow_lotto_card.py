"""Single editable SPY closing-window alert. All values come from the session record."""

from datetime import datetime
from math import isfinite

import discord

from app.bot.flow_delivery import TRACKER, spxw_line
from app.integrations.flow_quotes import MAX_SNAPSHOT_AGE
from app.services.flow_lotto import ENTRY_WINDOW, KEY
from app.services.trading_calendar import ET

_STATES = {
    "watch": ("待确认", 0xFFD166),
    "active": ("跟踪中", 0x56E6AC),
    "closed": ("跟踪结束", 0x8994A2),
    "skip": ("观望", 0x8994A2),
}


def _et(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(ET)


def _price(value) -> bool:
    return type(value) in (int, float) and isfinite(value) and value > 0


def _level(value: float) -> str:
    # Preserve sub-cent trigger and protection levels without padding ordinary quotes.
    whole, fraction = f"{value:,.4f}".split(".")
    return f"${whole}.{fraction.rstrip('0').ljust(2, '0')}"


def lotto_card(item: dict) -> discord.Embed:
    """Keep the original alert date in the body for Discord receipt recovery."""
    phase = item["phase"]
    status, colour = _STATES[phase]
    start = _et(item["start"])
    stamp = f"尾盘观察 · `{start:%Y-%m-%d %H:%M} ET`"
    card = discord.Embed(title=f"SPY LOTTO · 0DTE · {status}", colour=colour)
    card.set_footer(text="AXIS · 仅观察量价，未接入 MOC 失衡数据 · 不下单 · 可能损失全部权利金")
    if phase == "skip":
        card.description = f"{item.get('reason') or '未满足尾盘条件。'}\n{stamp}"
        return card

    finish = _et(item["finish"])
    side = {"CALL": "看涨", "PUT": "看跌"}[item["side"]]
    card.title = f"SPY LOTTO · 0DTE · {side} · {status}"
    lines = [f"**{item['contract']}**"] if item.get("contract") else []
    quote_at = _et(item["quote_at"]) if item.get("quote_at") else None
    if phase == "watch":
        ask = item.get("ask")
        if _price(ask) and item.get("contract") and quote_at:
            lines.append(f"候选卖一 **${ask:.2f}** · 每张权利金 ${ask * 100:,.2f}")
            lines.append(f"{quote_at:%H:%M:%S} ET 报价 · 尚未触发")
        else:
            lines.append("暂无合格卖一，等待确认。")
        direction = "上方" if item["side"] == "CALL" else "下方"
        cutoff = _et(item["cutoff"])
        card.add_field(
            name=f"确认条件 · 截至 {cutoff:%H:%M} ET（含）",
            value=(
                f"1 分钟收盘须在 **{_level(item['level'])}** 和 VWAP {direction}，"
                "成交量 ≥ 前 20 分钟均量。"
            ),
            inline=False,
        )
    else:
        entry, bid = item["entry"], item.get("bid")
        entered = _et(item["entry_at"])
        lines.append(
            f"{entered:%H:%M:%S} ET 确认卖一 **${entry:.2f}** · 每张权利金 ${entry * 100:,.2f}"
        )
        if _price(bid) and quote_at and quote_at >= entered:
            lines.append(f"{quote_at:%H:%M:%S} ET 买一 **${bid:.2f}** · **{bid / entry - 1:+.2%}**")
        else:
            lines.append("缺少有效买一，不计报价涨跌。")
        if item.get("reason"):
            lines.append(item["reason"])
        peak = item.get("peak")
        levels = f"SL **{_level(item['sl'])}**"
        if _price(peak):
            levels += f" · 最高买一 ${peak:.2f}"
        if phase == "active":
            tp = "+20% 已达，SL ≥ 确认卖一" if item.get("tp1") else "+20% 上移 SL 至确认卖一"
            levels += f"\n{tp} · +40% 结束跟踪"
        card.add_field(
            name="SPY 期权跟踪" if item.get("spxw") else "期权跟踪", value=levels, inline=False
        )

    if reference := spxw_line(item, compact=phase == "closed"):
        lines.append(f"\n{reference}")
    card.description = "\n".join([*lines, stamp])
    if phase != "closed":
        # Once confirmed, only the option quote advances. Spot and volume stay
        # frozen at the trigger bar, even when the tracking timestamp changes.
        asof = _et(item["asof"]) if phase == "watch" else _et(item["entry_at"])
        label = "确认时 " if phase == "active" else ""
        card.add_field(
            name=f"{label}{asof:%H:%M} ET · SPY ${item['spot']:,.2f}",
            value=(
                f"VWAP ${item['vwap']:,.2f} · 量比 {item['rvol']:.2f} 倍\n"
                f"不加仓 · 最迟 {finish:%H:%M} ET 结束跟踪"
            ),
            inline=False,
        )
    return card


async def publish_lotto(state: dict, send, now: datetime) -> None:
    """One message per session. Never start late or silently promote a stale entry."""
    item = state.get(KEY)
    receipts = state.get("receipts", {})
    existing = receipts.get(KEY)
    if not item or existing == "deleted":
        return
    start = _et(item["start"])
    minute = now.replace(second=0, microsecond=0)
    if not existing and (minute != start or state.get("finished")):
        return
    last = receipts.get(KEY + "_slot", "")
    phase = item["phase"]
    if phase == "watch" and existing:
        return
    if phase in ("watch", "active") and not last.startswith("active:"):
        quote = _et(item["entry_at"] if phase == "active" else item["quote_at"])
        if (
            now - quote > MAX_SNAPSHOT_AGE
            or now >= quote.replace(second=0, microsecond=0) + ENTRY_WINDOW
        ):
            item.update(phase="skip", reason="发送前报价已过期，本次不追价")
            phase = "skip"
    slot = phase
    if phase == "active":
        trail = int(bool(item["plan"].get("trail_active")))
        slot = (
            f"active:{item['asof']}:{trail}:{int(item['tp1'])}:{int(item.get('bid') is not None)}"
        )
    if slot != last:
        await send(TRACKER, KEY, lotto_card(item), slot=slot, silent=bool(existing))
