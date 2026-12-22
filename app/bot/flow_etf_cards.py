"""Private ETF and equity breakout warnings, rendered from frozen event data."""

from datetime import datetime, timedelta

import discord

from app.integrations.flow_quotes import MAX_SNAPSHOT_AGE
from app.services.flow_etf import MINUTE, WARNING_TIMING, marker
from app.services.flow_universe import ACTIVE_ETFS
from app.services.trading_calendar import ET

_STATES = {
    "updated": ("观察已确认", 0x8994A2),
    "pending": ("待确认", 0xFFD166),
    "confirmed": ("已确认", 0x56E6AC),
    "failed": ("未守住", 0xDE8884),
    "expired": ("已过期", 0x8994A2),
    "unpriced": ("正股已确认", 0x79CABF),
    "official": ("正式跟踪中", 0x79CABF),
}
_LIVE_STATES = {
    "pending": _STATES["pending"],
    "failed": ("未确认", 0xDE8884),
    "expired": _STATES["expired"],
    "unpriced": ("报价未通过", 0x8994A2),
    "blocked": ("未通过风控", 0x8994A2),
    "official": ("已确认", 0x79CABF),
}
_EARLY_SKIPS = {
    "expired": "已错过有效入场时段。",
    "blocked": "未通过策略风控检查。",
    "failed": "未通过突破条件复核。",
    "unpriced": "触发时未筛到合格的期权报价。",
    "timeout": "触发时查询期权报价超时。",
    "screen_error": "触发时未能完成期权筛选。",
}


def _et(value: str) -> datetime:
    stamp = datetime.fromisoformat(value)
    return stamp.astimezone(ET) if stamp.tzinfo else stamp.replace(tzinfo=ET)


def etf_card(item: dict) -> discord.Embed:
    """Render one alert or its resolution without consulting the clock or broker."""
    up = item["side"] == "CALL"
    direction = "向上突破" if up else "向下跌破"
    level = f"${item['level']:,.2f}"
    status = item["status"]
    live = item.get("live", False)
    early = live and item.get("entry_timing") == WARNING_TIMING
    option = item.get("option")
    if status == "confirmed" and not (
        option
        and option.get("contract")
        and 0 < (option.get("bid") or 0) <= (option.get("ask") or 0) < float("inf")
    ):
        status = "unpriced"
    label, colour = (_LIVE_STATES if live else _STATES)[status]
    trigger = _et(item["ts"])
    due = _et(item["due"])
    lines = [f"**{direction} {level}** · 触发 ${item['price']:,.2f} · 量比 {item['rvol']:.2f} 倍"]
    if early:
        if status == "official":
            label = "跟踪中"
            lines.append("入场信号已发送，后续提醒请看 **⚡・交易信号**。")
        else:
            label = "已跳过"
            lines.append(_EARLY_SKIPS.get(item.get("skip_reason", status), "未能核实入场条件。"))
    elif status == "pending":
        condition = "高于" if up else "低于"
        lines.append(
            f"**{due:%H:%M} ET** 看 3 分钟收盘，{condition} {level} 且 5 分钟方向不变才确认。"
        )
    elif status == "expired":
        if item.get("skip_reason") == "timing_changed":
            lines.append("入场时点已调整，本条旧预警不补发入场。")
        else:
            lines.append("行情已过时，跳过本次确认。")
    else:
        if item.get("close") is not None:
            lines.append(f"{due:%H:%M} ET · 3 分钟收盘 **${item['close']:,.2f}**")
        if status == "failed":
            held = (item.get("close", item["level"]) - item["level"]) * (1 if up else -1)
            if held > 0:
                lines.append("价格仍在区间外，但方向条件未延续，观察结束。")
            else:
                lines.append("价格跌回突破位，观察结束。" if up else "价格收回跌破位，观察结束。")
        elif status == "updated":
            lines.append("已确认，期权报价见后续确认卡。")
        elif status == "unpriced":
            if live:
                lines.append("未筛到合格的期权报价，本次不入场。")
            else:
                lines.append("未筛到合格的期权报价，仅记录正股走势。")
        elif status == "blocked":
            lines.append("不符合正式跟踪的风控条件，本次不入场。")
        elif status == "official":
            if live:
                lines.append("已进入正式跟踪，入场及后续提醒请看 **⚡・交易信号**。")
            else:
                lines.append("已进入正式跟踪，以正式入场卡为准。")

    # Delivery recovery compares the body, not the footer. Keep the original ET
    # session and minute visible even when this message is edited or replayed.
    lines.append(f"触发时间 `{trigger:%Y-%m-%d %H:%M} ET`")
    card = discord.Embed(
        title=f"{item['symbol']} · {'看涨' if up else '看跌'} · {label}",
        description="\n".join(lines),
        colour=colour,
    )
    if status == "confirmed":
        ask = option["ask"]
        card.add_field(
            name=option["contract"],
            value=f"参考卖一 **${ask:.2f}** · 买卖价差 ${ask - option['bid']:.2f}",
            inline=False,
        )
    if status in {"pending", "confirmed"}:
        card.add_field(
            name=f"15 分钟 · {item['bias15']}",
            value=(
                f"区间 ${item['low15']:,.2f} – ${item['high15']:,.2f}\n"
                f"5 分钟 VWAP ${item['vwap']:,.2f}"
            ),
            inline=False,
        )
    if live:
        note = "预警不代表入场，以「交易信号」为准" if status == "pending" else "仅行情提醒"
        strategy = "多周期突破" if item["symbol"] in ACTIVE_ETFS else "个股多周期突破"
        card.set_footer(text=f"AXIS · {strategy} · {note}")
    else:
        card.set_footer(text="AXIS · 仅供观察 · 非正式入场 · 不计战绩")
    return card


async def publish_etf(state: dict, send, clock) -> None:
    """Immediate entries get a status only. Deferred entries edit their original warning."""
    receipts = state.get("receipts", {})
    for item in state.get("etf_watch", {}).get("events", []):
        # Edits must return to the original room even after the daily ranking changes.
        room = "flow_market" if item["symbol"] in ACTIVE_ETFS else "flow_radar"
        key = marker(item)
        stamp = datetime.fromisoformat(item["ts"])
        due = datetime.fromisoformat(item["due"])
        status = item["status"]
        if status == "sending" or (item.get("live") and status not in _LIVE_STATES):
            continue
        if item.get("live") and item.get("entry_timing") == WARNING_TIMING:
            if status == "pending" or receipts.get(key + "_slot") == status:
                continue
            if status == "official":
                # A reference to the entry may be posted only after the tracker acknowledged it.
                entries = state.get("trend", {}).get("receipts", {})
                entry = entries.get(f"entry{item.get('entry_index')}")
                if type(entry) is not int or entry <= 0:
                    continue
            if key not in receipts and (
                state.get("finished") or not stamp <= clock() < stamp + MINUTE
            ):
                continue
            await send(room, key, etf_card(item), slot=status, silent=True)
            continue
        if status == "pending" and (
            state.get("finished") or clock() >= due + timedelta(seconds=26)
        ):
            status = item["status"] = "expired"
        if status == "pending":
            if key not in receipts and stamp <= clock() < stamp + MINUTE:
                await send(room, key, etf_card(item), slot=status)
            continue
        if type(receipts.get(key)) is not int or receipts[key] <= 0:
            continue
        if status == "confirmed":
            second = key + "_confirm"
            if second not in receipts:
                quote = item.get("option") or {}
                stamp = datetime.fromisoformat(quote.get("timestamp", item["due"]))
                if (
                    state.get("finished")
                    or clock() >= due + MINUTE
                    or clock() - stamp > MAX_SNAPSHOT_AGE
                ):
                    status = item["status"] = "expired"
                elif due <= clock():
                    await send(room, second, etf_card(item))
                    if second not in receipts:
                        continue
                else:
                    continue
            if status == "confirmed":
                status = "updated"
        if receipts.get(key + "_slot") != status:
            card = etf_card(dict(item, status=status))
            await send(room, key, card, slot=status, silent=True)
