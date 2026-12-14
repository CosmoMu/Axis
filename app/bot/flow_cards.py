"""Private FLOW dashboards. All prices refer to completed underlying minutes."""

from __future__ import annotations

from datetime import datetime, time, timedelta

import discord

from app.integrations.flow_quotes import ETF_FUTURES, SYMBOLS
from app.services.flow_strategy import Bar, _close, _sessions
from app.services.flow_watch import LIFETIME, NAMES, WatchEvent
from app.services.flow_weighted import ACTIVE, candidates
from app.services.trading_calendar import ET

_MISSING = "分钟数据不可用 · 等待当日连续行情"
_NAMES = {"SPY": "标普 500", "QQQ": "纳斯达克 100", "GLD": "黄金"}


def _et(ts: datetime) -> datetime:
    return ts.astimezone(ET) if ts.tzinfo else ts.replace(tzinfo=ET)


def _card(name: str, now: datetime, demo: bool) -> discord.Embed:
    mode = "内部测试 · 历史回放" if demo else "OpenD 真实行情 · 盘中模拟"
    card = discord.Embed(
        title=f"AXIS · {name}",
        description=f"**{mode}**　`{_et(now):%Y-%m-%d %H:%M} ET`",
        color=0x86F7A8,
    )
    card.set_footer(text="仅用已收盘的 1 分钟行情 · 仅供研究")
    return card


def _rows(bars: dict[str, list[Bar]], symbol: str, now: datetime) -> list[Bar]:
    # Same session rules as the strategy. Never present an earlier minute as current.
    end = _et(now).replace(second=0, microsecond=0)
    opened = end.replace(hour=9, minute=30)
    minute_bars = [b for b in bars.get(symbol, []) if opened < _et(b.ts) <= end]
    rows = _sessions(minute_bars, complete=False).get(end.date())
    return rows if rows and rows[-1].ts == end else []


def _vwap(rows: list[Bar]) -> float | None:
    volume = sum(b.volume for b in rows)
    if not volume:
        return None
    return sum((b.high + b.low + b.close) / 3 * b.volume for b in rows) / volume


def _opening(rows: list[Bar]) -> tuple[float, float]:
    return min(b.low for b in rows[:30]), max(b.high for b in rows[:30])


def _position(price: float, low: float, high: float) -> str:
    return "区间上方" if price > high else "区间下方" if price < low else "区间内"


def market(bars: dict[str, list[Bar]], now: datetime, demo: bool = False) -> discord.Embed:
    card = _card("大盘看板", now, demo)
    card.description += "\n开盘区间取 09:30–10:00 的高低点，VWAP 从开盘起累计。"
    for symbol in ETF_FUTURES:
        rows = _rows(bars, symbol, now)
        if not rows:
            card.add_field(name=symbol, value=_MISSING, inline=False)
            continue
        price = rows[-1].close
        change = price / rows[0].open - 1
        vwap = _vwap(rows)
        average = "VWAP 不可用"
        if vwap is not None:
            average = f"VWAP ${vwap:,.2f} · 较均价 {price / vwap - 1:+.2%}"
        opening = f"开盘区间形成中 · {len(rows)}/30 分钟"
        if len(rows) >= 30:
            low, high = _opening(rows)
            opening = f"低 ${low:,.2f}　高 ${high:,.2f} · {_position(price, low, high)}"
        card.add_field(
            name=f"{symbol} · {_NAMES[symbol]}　${price:,.2f} · 较开盘 {change:+.2%}",
            value=f"{average}\n{opening}",
            inline=False,
        )
    return card


def _window(now: datetime) -> tuple[str, bool]:
    """First eligible close follows the 30-minute opening range. Respect short sessions."""
    now = _et(now)
    close = _close(now.date())
    if not close:
        return "今日休市", False
    # The service stops entries five minutes before close, including that minute.
    last = (close - timedelta(minutes=6)).time()
    regular = [(time(10, 1), time(11, 30)), (time(13, 30), time(15, 20))]
    windows = [(start, min(stop, last)) for start, stop in regular if start <= last]
    if not windows:
        return "今日无观察时段", False
    minute = now.time().replace(second=0, microsecond=0)
    active = any(start <= minute <= stop for start, stop in windows)
    times = " / ".join(f"{start:%H:%M}–{stop:%H:%M}" for start, stop in windows)
    if active:
        phase = "观察中"
    elif minute < windows[0][0]:
        phase = "等待首破时段"
    elif minute > windows[-1][1]:
        phase = "今日观察结束"
    else:
        phase = "午间暂停"
    return f"{times} ET · {phase}", active


def _radar_row(symbol: str, rows: list[Bar], active: bool) -> tuple[str, str]:
    price = rows[-1].close
    name = f"{symbol} · ${price:,.2f}"
    low, high = _opening(rows)
    if len(rows) < 30:
        return name, f"暂低 ${low:,.2f}　暂高 ${high:,.2f} · {len(rows)}/30 分钟"

    # The first *close* consumes its side even outside the window or below the score cutoff.
    above = next((b.ts for b in rows[30:] if b.close > high), None)
    below = next((b.ts for b in rows[30:] if b.close < low), None)
    up = f"{above:%H:%M} 首破" if above else "未破"
    down = f"{below:%H:%M} 首破" if below else "未破"
    levels = f"上沿 ${high:,.2f}（{up}）　下沿 ${low:,.2f}（{down}）"
    if rows[-1].ts not in (above, below):
        status = "双向首破已结束" if above and below else _position(price, low, high)
        return f"{name} · {status}", levels

    direction = "首次上破" if above == rows[-1].ts else "首次下破"
    result = "时段外"
    if active:
        item = next(
            candidates(
                rows, ACTIVE.family, latest=True, require_equity_cost=symbol not in ETF_FUTURES
            ),
            None,
        )
        result = "未通过筛选"
        if item:
            score = item.score(ACTIVE.profile)
            result = f"匹配 {score}/100" + (" · 未达标" if score < ACTIVE.minimum else "")
    return f"{name} · {direction} · {result}", levels


def radar(bars: dict[str, list[Bar]], now: datetime, demo: bool = False) -> discord.Embed:
    card = _card("突破雷达", now, demo)
    window, active = _window(now)
    card.description += (
        f"\n{ACTIVE.label}\n{window}\n开盘 30 分钟后，每侧只看首次 1 分钟收盘越界，错过不补。"
    )
    if not demo:
        card.description += (
            "\n**短线观察** · 09:36 起看 5 / 15 分钟首破和滚动 20 分钟突破。"
            "午间继续，每张跟踪 5 分钟，不计战绩。"
        )
    card.set_footer(text="匹配分不代表胜率 · 模拟入场还需通过报价和风控检查")
    for symbol in SYMBOLS:
        rows = _rows(bars, symbol, now)
        name, value = _radar_row(symbol, rows, active) if rows else (symbol, _MISSING)
        card.add_field(name=name, value=value, inline=False)
    return card


def research(bars: dict[str, list[Bar]], now: datetime, demo: bool = False) -> discord.Embed:
    card = _card("多周期研究", now, demo)
    card.description += "\n近 5、15、60 分钟涨跌幅，均从各时段首分钟开盘价算起。"
    for symbol in ETF_FUTURES:
        rows = _rows(bars, symbol, now)
        if not rows:
            card.add_field(name=symbol, value=_MISSING, inline=False)
            continue
        price = rows[-1].close
        moves = []
        for n in (5, 15, 60):
            value = f"{price / rows[-n].open - 1:+.2%}" if len(rows) >= n else "—"
            moves.append(f"{n} 分 {value}")
        card.add_field(
            name=f"{symbol} · {_NAMES[symbol]}　${price:,.2f}",
            value="　".join(moves),
            inline=False,
        )
    card.add_field(
        name="查个股或 ETF",
        value="在本频道或会员交流输入 `/research ticker:SPY`，将 SPY 换成目标代码。",
        inline=False,
    )
    card.set_footer(text="仅用当日已收盘的分钟行情 · — 表示时长不足")
    return card


def _price(number: float) -> str:
    return (
        f"${number:,.4f}".rstrip("0").rstrip(".")
        if number != round(number, 2)
        else f"${number:,.2f}"
    )


def watch_card(item: dict, event: WatchEvent, radar_link: str | None) -> discord.Embed:
    """A single, silent underlying observation, edited in place through minute five."""
    up = event.side == "CALL"
    direction = "上破" if up else "下破"
    slot = item["slot"]
    last = item["last"]
    beyond = last is not None and (last > event.level if up else last < event.level)
    if item.get("gap"):
        status = "行情不完整，未判定"
    elif not slot:
        status = "等待下一根分钟线"
    elif not beyond:
        status = "收在边界或已回到区间内"
    elif item["retest"]:
        status = "回测边界后再次越界"
    else:
        status = "每分钟收盘均在突破一侧"
    period = "观察结束" if slot == LIFETIME else "跟踪中"
    card = discord.Embed(
        title=f"{event.symbol} · {NAMES[event.kind]}区间{direction}",
        description=(
            f"**短线观察 · 非入场**　`{event.ts:%Y-%m-%d %H:%M} ET`\n"
            f"区间{'上沿' if up else '下沿'} **{_price(event.level)}**　"
            f"突破收盘 **{_price(event.price)}**"
        ),
        colour=0x79CABF if beyond else 0x8994A2,
    )

    def direction_text(value):
        return "形成中" if value is None else "同向" if value else "未同向"

    card.add_field(
        name="触发时的量价",
        value=f"相对量 {event.volume_ratio:.2f} 倍　日内均价 {_price(event.vwap)}\n"
        f"5 分钟 {direction_text(event.aligned_5)}　·　15 分钟 {direction_text(event.aligned_15)}",
        inline=False,
    )
    price = f"{_price(last)}　" if slot and last is not None else ""
    card.add_field(
        name=f"{period} · {slot}/{LIFETIME} 分钟", value=f"{price}{status}", inline=False
    )
    if radar_link:
        card.add_field(name="盘面", value=f"[查看今日突破雷达]({radar_link})", inline=False)
    card.set_footer(text="AXIS · 仅观察标的分钟收盘 · 不计战绩")
    return card
