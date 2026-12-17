"""One private, editable observation per original breakout across both FLOW books."""

from collections.abc import Callable
from datetime import datetime
from decimal import Decimal

import discord

from app.bot.flow_cards import EQUITIES, _et
from app.services.flow_retest import MINUTE, RECLAIM, WAITING

_STATES = {
    "waiting": ("待回踩", 0xFFD166),
    "armed": ("待二次突破", 0xFFD166),
    "failed": ("未守住", 0xDE8884),
    "invalid": ("已取消", 0x8994A2),
    "expired": ("已过期", 0x8994A2),
    "unpriced": ("已跳过", 0x8994A2),
    "confirmed": ("已确认", 0x56E6AC),
}
# A shared alert may have a delivered entry in one book and a rejected quote in the other.
_PRIORITY = ("expired", "invalid", "failed", "unpriced", "waiting", "armed", "sending", "confirmed")


def _price(value: float) -> str:
    """Keep the actual barrier, including any sub-cent precision."""
    whole, _, decimals = f"{Decimal(str(value)):,f}".partition(".")
    return f"${whole}.{decimals.rstrip('0').ljust(2, '0')}"


def marker(item: dict) -> str:
    at = _et(datetime.fromisoformat(item["ts"]))
    return f"retest_{item['symbol']}_{at:%Y%m%d%H%M}_{item['side']}_{_price(item['level'])}"


def retest_card(item: dict) -> discord.Embed:
    """Render only the underlying setup. Option prices belong to the separate entry card."""
    up = item["side"] == "CALL"
    direction = "看涨" if up else "看跌"
    edge = "突破位" if up else "跌破位"
    status = item["status"]
    label, colour = _STATES[status]
    start = _et(datetime.fromisoformat(item["ts"]))
    lines = [
        f"**{edge} {_price(item['level'])}** · {item['score']}/100 分 · 量比 {item['rvol']:.2f} 倍"
    ]
    if status == "waiting":
        if not up:
            label = "待反抽"
        lines.append(
            "等缩量回踩，1 分钟收在突破位上方，出现长下影或阳线反包。"
            if up
            else "等缩量反抽，1 分钟收在跌破位下方，出现长上影或阴线反包。"
        )
        if item["score"] < RECLAIM:
            lines.append("之后还需收盘突破回踩线高点。" if up else "之后还需收盘跌破反抽线低点。")
    elif status == "armed":
        if not up:
            label = "待二次跌破"
        condition = "高于回踩线高点" if up else "低于反抽线低点"
        lines.append(f"等后续 1 分钟收盘{condition} **{_price(item['pivot'])}**。")
    elif status == "failed":
        lines.append("连续两根 1 分钟线收回区间内，取消观察。")
    elif status == "invalid":
        lines.append("已触及原目标或失效位，取消观察。")
    elif status == "expired":
        lines.append("观察超时或行情不完整，停止等待。")
    elif status == "unpriced":
        lines.append("报价或风控未通过，本次跳过。")
    elif status == "confirmed":
        lines.append("已发布入场卡，请查看 **⚡・交易信号**。")

    # The original date and minute in the body also identify retries after a lost commit.
    stamp = f"触发 `{start:%Y-%m-%d %H:%M} ET`"
    if status in WAITING:
        end = _et(datetime.fromisoformat(item["deadline"]))
        stamp += f" · 截至 {end:%H:%M} ET"
    lines.append(stamp)
    card = discord.Embed(
        title=f"{item['symbol']} · {direction}观察 · {label}",
        description="\n".join(lines),
        colour=colour,
    )
    card.set_footer(text="AXIS · 仅观察，入场以「交易信号」为准")
    return card


def _delivered(value) -> bool:
    return type(value) is int and value > 0


def _resolve(book: dict, item: dict, closed: bool, now: datetime) -> None:
    if item["status"] == "sending":
        index = item["entry_index"]
        trades = book.get("trades", [])
        if closed or (0 <= index < len(trades) and trades[index].get("missed_entry")):
            item["status"] = "expired"
        elif _delivered(book.get("receipts", {}).get(f"entry{index}")):
            item["status"] = "confirmed"
    elif item["status"] in WAITING:
        if closed or now >= _et(datetime.fromisoformat(item["deadline"])) + MINUTE:
            item["status"] = "expired"


async def publish_retests(
    state: dict, trend: dict | None, send, now: datetime | Callable[[], datetime]
) -> None:
    """Issue a fresh alert once. All later transitions edit its original receipt silently."""
    groups = {}
    for book in (state, trend or {}):
        for item in book.get("retests", []):
            if item["symbol"] in EQUITIES or item["symbol"] == "GLD":
                groups.setdefault(marker(item), []).append((book, item))

    receipts = state.get("receipts", {})
    for key, pairs in groups.items():
        observed = _et(now() if callable(now) else now)
        for book, event in pairs:
            _resolve(book, event, bool(state.get("finished") or book.get("finished")), observed)
        item = max((e for _, e in pairs), key=lambda e: _PRIORITY.index(e["status"]))
        status = item["status"]
        if status == "sending":
            continue
        editing = key in receipts
        if editing:
            if not _delivered(receipts[key]):
                continue
        else:
            start = _et(datetime.fromisoformat(item["ts"]))
            if status != "waiting" or not start <= observed < start + MINUTE:
                continue
        slot = f"armed_{_price(item['pivot'])}" if status == "armed" else status
        if receipts.get(key + "_slot") == slot:
            continue
        room = "flow_market" if item["symbol"] == "GLD" else "flow_radar"
        await send(room, key, retest_card(item), slot=slot, silent=editing)
