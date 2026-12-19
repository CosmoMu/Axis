"""A single Chinese conditional market plan, separate from live entry alerts."""

from __future__ import annotations

from datetime import date, datetime

import discord

from app.integrations.flow_premarket import MarketInput
from app.services.flow_opening import previous_session
from app.services.flow_premarket import SYMBOLS, Plan, plan
from app.services.flow_strategy import _close
from app.services.trading_calendar import ET


def title(day: date) -> str:
    return f"🧭 盘前交易计划 · {day:%Y-%m-%d}"


def _price(value: float) -> str:
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _reference(symbol: str, row: Plan) -> str:
    if row.pre_at is None:
        return f"**{symbol}**　前收 {_price(row.prior)}"
    return (
        f"**{symbol}**　{row.pre_at:%H:%M} 盘前 {_price(row.reference)}"
        f"（较前收 {row.reference / row.prior - 1:+.2%}）"
    )


def _path(symbol: str, levels: tuple[float, ...], side: str) -> str:
    trigger, *targets = map(_price, levels)
    return f"**{symbol}**　{side} **{trigger}** → " + " → ".join(targets)


def _context(rows: dict[str, Plan]) -> str:
    etfs = [rows.get(key) for key in ("SPY", "QQQ")]
    if not all(row and row.pre_at for row in etfs):
        return "盘前报价不全，开盘先看价格能否站稳前收。"
    if all(row.reference > row.prior for row in etfs):
        return "SPY 和 QQQ 盘前均高于前收，先看开盘回踩能否守住前收。"
    if all(row.reference < row.prior for row in etfs):
        return "SPY 和 QQQ 盘前均低于前收，先看开盘反弹能否收复前收。"
    return "两只 ETF 盘前没有一致方向，等开盘后确认。"


def _focus(rows: dict[str, Plan]) -> str:
    if "SPY" in rows and "QQQ" in rows:
        spy, qqq = rows["SPY"], rows["QQQ"]
        return (
            f"SPY 站上 {_price(spy.up[0])}，同时 QQQ 站上 {_price(qqq.up[0])}，"
            "再看上方目标。\n"
            f"若两者分别失守 {_price(spy.down[0])} 和 {_price(qqq.down[0])}，"
            "关注下方支撑。只有一个确认时，先按分化看。"
        )
    symbol, row = next(iter(rows.items()))
    return f"{symbol} 留在 {_price(row.down[0])}–{_price(row.up[0])} 之间时，先按区间震荡看。"


def build_card(market: dict[str, MarketInput], now: datetime) -> discord.Embed | None:
    now = now.astimezone(ET)
    day = now.date()
    end = _close(day)
    if not end:
        return None
    rows = {s: row for s in SYMBOLS if s in market and (row := plan(s, market[s], now)) is not None}
    if not rows:
        return None
    lines = [f"`{now:%H:%M} ET`　·　前收取自 {previous_session(day):%m/%d}", _context(rows)]
    if end.hour < 16:
        lines.append(f"**今天 {end:%H:%M} ET 提前收市**，留意尾盘流动性。")
    lines.extend(_reference(s, row) for s, row in rows.items())
    unavailable = [s for s in SYMBOLS if s not in rows]
    if unavailable:
        lines.append(f"{'、'.join(unavailable)} 暂无可核验的独立日线。")
    card = discord.Embed(title=title(day), description="\n".join(lines), colour=0x70D5B6)
    for label, side, attr in (("🟢 多头路径", "突破", "up"), ("🔴 空头路径", "跌破", "down")):
        paths = [_path(s, getattr(row, attr), side) for s, row in rows.items()]
        card.add_field(name=label, value="\n".join(paths), inline=False)
    card.add_field(name="🎯 核心观察位", value=_focus(rows), inline=False)
    card.add_field(
        name="怎样才算确认",
        value=(
            "开盘后等 5 分钟 K 线收在关口外。只刺穿不算，收回区间则原路径失效。"
            "若跳空越过关口，先看回踩或反抽能否守住。"
        ),
        inline=False,
    )
    return card.set_footer(text="AXIS · 日线结构与波幅推算 · 仅供研究，不构成投资建议")
