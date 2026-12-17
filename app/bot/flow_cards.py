"""Private FLOW dashboards. All prices refer to completed underlying minutes."""

from __future__ import annotations

from datetime import datetime, time, timedelta

import discord

from app.services.flow_strategy import Bar, _close, _sessions
from app.services.flow_universe import ACTIVE_ETFS, ACTIVE_SYMBOLS, live_equities
from app.services.flow_watch import (
    LIFETIME,
    NAMES,
    WatchEvent,
    watch_end,
    watch_levels,
    watch_outcome,
)
from app.services.flow_weighted import ACTIVE, candidates
from app.services.trading_calendar import ET

EQUITIES = tuple(symbol for symbol in ACTIVE_SYMBOLS if symbol not in ACTIVE_ETFS)
_MISSING = "分钟数据不可用 · 等待当日连续行情"
_NAMES = {"SPY": "标普 500", "QQQ": "纳斯达克 100"}


def _et(ts: datetime) -> datetime:
    return ts.astimezone(ET) if ts.tzinfo else ts.replace(tzinfo=ET)


def _card(name: str, now: datetime, demo: bool) -> discord.Embed:
    mode = "内部测试 · 历史回放" if demo else "OpenD 真实行情 · 盘中监测"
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


def _moves(rows: list[Bar]) -> str:
    price = rows[-1].close
    moves = []
    for n in (5, 15, 60):
        value = f"{price / rows[-n].open - 1:+.2%}" if len(rows) >= n else "—"
        moves.append(f"{n} 分 {value}")
    return "　".join(moves)


def market(bars: dict[str, list[Bar]], now: datetime, demo: bool = False) -> discord.Embed:
    card = _card("市场脉搏", now, demo)
    card.description += "\n开盘区间取 09:30–10:00 的高低点，VWAP 从开盘起累计。"
    card.description += "\n5 / 15 / 60 分钟涨跌从各时段开盘价起算，— 表示时长不足。"
    for symbol in ACTIVE_ETFS:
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
            value=f"{average}\n{opening}\n{_moves(rows)}",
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
                rows, ACTIVE.family, latest=True, require_equity_cost=symbol not in ACTIVE_ETFS
            ),
            None,
        )
        result = "未通过筛选"
        if item:
            score = item.score(ACTIVE.profile)
            result = f"匹配 {score}/100" + (" · 未达标" if score < ACTIVE.minimum else "")
    return f"{name} · {direction} · {result}", levels


def _opening_summary(sessions: dict[str, list[Bar]], now: datetime) -> str:
    """Summarize current location, without implying a fresh breakout or a trade."""
    when = _et(now)
    close = _close(when.date())
    if not close:
        return "今日休市"
    ready = {s: rows for s, rows in sessions.items() if rows}
    if not ready:
        return "暂无完整行情，等待更新。"
    if when.time() < time(10):
        lines = ["开盘区间还在形成，10:00 确定高低点。"]
    else:
        groups = {"高于区间": [], "低于区间": [], "区间内": []}
        for symbol, rows in ready.items():
            low, high = _opening(rows)
            price = rows[-1].close
            location = "高于区间" if price > high else "低于区间" if price < low else "区间内"
            groups[location].append(symbol)
        lines = ["**开盘区间** · 09:30–10:00 ET"]
        lines.extend(f"{label}　**{'、'.join(names)}**" for label, names in groups.items() if names)
    missing = [s for s in sessions if s not in ready]
    if missing:
        lines.append("缺少行情　" + "、".join(missing))
    return "\n".join(lines)


def _next_levels(rows: list[Bar], *, compact: bool = False) -> str:
    """Display the exact observation range for the next minute, not the W1 bounds."""
    now = rows[-1].ts
    end = watch_end(now)
    if not end or now >= end:
        return "观察结束" if compact else "今日个股观察已结束"
    levels = watch_levels(rows, len(rows))
    if not levels:
        return f"开盘 5 分钟形成中 · {len(rows)}/5"
    kind, high, low = levels
    levels_text = f"↑ {_price(high)}　↓ {_price(low)}"
    return levels_text if compact else f"观察边界 · {NAMES[kind]}　{levels_text}"


def _hot_row(symbol: str, rows: list[Bar]) -> str:
    """Use the same next-minute levels as the fixed watchlist in a compact row."""
    name = f"**{symbol}**"
    if not rows:
        return f"{name}　等待分钟行情"
    return f"{name} {_price(rows[-1].close)}　{_next_levels(rows, compact=True)}"


def radar(bars: dict[str, list[Bar]], now: datetime, demo: bool = False) -> discord.Embed:
    card = _card("个股雷达", now, demo)
    window, active = _window(now)
    sessions = {s: _rows(bars, s, now) for s in live_equities()}
    hot = [s for s in sessions if s not in EQUITIES]
    summary = _opening_summary(sessions, now)
    if demo:
        card.description += f"\n{summary}"
    else:
        card.description = f"{summary}\n`{_et(now):%H:%M} ET` · 价格观察 · 非入场信号"
    if hot:
        card.description += f"\n固定 {len(EQUITIES)} 只 · 热门 {len(hot)} 只"
    for symbol in EQUITIES:
        rows = sessions[symbol]
        if not rows:
            card.add_field(name=symbol, value=_MISSING, inline=False)
            continue
        name, value = _radar_row(symbol, rows, active)
        card.add_field(name=name, value=f"{_next_levels(rows)}\n首破 · {value}", inline=False)
    # A field per ticker would exceed Discord's 25-field limit on a full trading day.
    for i in range(0, len(hot), 5):
        batch = hot[i : i + 5]
        card.add_field(
            name=f"热门个股 · {i + 1}–{i + len(batch)}　分钟收盘与观察边界",
            value="\n".join(_hot_row(s, sessions[s]) for s in batch),
            inline=False,
        )
    detail = (
        "**个股观察** · 09:36 起跟踪开盘 5 / 15 分钟、滚动 20 分钟边界。"
        "午间继续，触发后 5 分钟更新原卡。\n"
        f"**首破记录** · {ACTIVE.label}\n{window}\n"
        "仅记录首次收在开盘半小时区间外的分钟线，上下各一次。"
    )
    card.add_field(name="判断规则", value=detail, inline=False)
    source = "" if demo else f"OpenD 真实行情 · {_et(now):%Y-%m-%d} · "
    card.set_footer(text=source + "匹配分不代表胜率 · 正式入场另发信号卡")
    return card


def research(bars: dict[str, list[Bar]], now: datetime, demo: bool = False) -> discord.Embed:
    card = _card("多周期研究", now, demo)
    card.description += "\n近 5、15、60 分钟涨跌幅，均从各时段首分钟开盘价算起。"
    for symbol in ACTIVE_ETFS:
        rows = _rows(bars, symbol, now)
        if not rows:
            card.add_field(name=symbol, value=_MISSING, inline=False)
            continue
        price = rows[-1].close
        card.add_field(
            name=f"{symbol} · {_NAMES[symbol]}　${price:,.2f}",
            value=_moves(rows),
            inline=False,
        )
    card.add_field(
        name="查个股或 ETF",
        value="在会员交流输入 `/research ticker:SPY`，将 SPY 换成目标代码。",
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


def _watch_status(item: dict, event: WatchEvent) -> str:
    last = item["last"]
    if item.get("gap") or last is None:
        return "行情不完整，无法确认结果"
    if not item["slot"]:
        return "等待下一分钟收盘"
    if last == event.level:
        return "回到突破价"
    if event.side == "CALL":
        if last < event.level:
            return "已跌回下方"
        return "再次站上" if item["retest"] else "仍在上方"
    if last > event.level:
        return "已涨回上方"
    return "再次跌破" if item["retest"] else "仍在下方"


def watch_card(item: dict, event: WatchEvent, radar_link: str | None) -> discord.Embed:
    """Put the price and outcome before the evidence behind the original alert."""
    up = event.side == "CALL"
    direction = "向上突破" if up else "向下跌破"
    slot = item["slot"]
    last = None if item.get("gap") else item["last"]
    level = event.level

    # Retain sub-cent precision when rounding would make a crossing look like a tie.
    def price(value: float) -> str:
        if round(value, 2) == round(level, 2):
            return _price(value)
        return f"${value:,.2f}"

    trigger = _et(event.ts)
    stamp = trigger + timedelta(minutes=slot)
    status = _watch_status(item, event)
    outcome = watch_outcome(item, event)
    prefix = f"{slot} 分钟后" if slot else "刚收于"
    lead = f"{prefix} **{price(last)}** · {status}" if last is not None else status
    period = "观察结束" if slot == LIFETIME else f"观察中 {slot}/{LIFETIME}"
    card = discord.Embed(
        title=f"{event.symbol} · {direction} {_price(level)} · {outcome}",
        description=f"{lead}\n{stamp:%H:%M} ET · {period} · 非入场信号",
        colour={"已确认": 0x79CABF, "回落": 0xD7AD62, "失效": 0xDE8884}.get(outcome, 0x8994A2),
    )

    def direction_text(value: bool | None) -> str:
        if value is None:
            return "形成中"
        return ("跟涨" if up else "跟跌") if value else ("未跟涨" if up else "未跟跌")

    span = "此前 20 分钟" if event.kind == "R20" else NAMES[event.kind]
    extreme = "高点" if up else "低点"
    card.add_field(
        name=f"触发详情 · {trigger:%H:%M} ET",
        value=(
            f"{span}{extreme} {_price(level)} · 当分钟收于 {price(event.price)}\n"
            f"成交量为前 {min(event.index, 10)} 分钟中位数的 {event.volume_ratio:.2f} 倍\n"
            f"日内均价 ${event.vwap:,.2f}\n"
            f"5 分钟{direction_text(event.aligned_5)} · 15 分钟{direction_text(event.aligned_15)}"
        ),
        inline=False,
    )
    finish = trigger + timedelta(minutes=LIFETIME)
    fourth = finish - timedelta(minutes=1)
    side = "高于" if up else "低于"
    fail = "低于" if up else "高于"
    check = f"两根均{side} {_price(level)} 确认。第 5 根{fail}该价则失效，其余为回落。"
    if slot == LIFETIME:
        if outcome == "数据不足":
            check = "行情缺失，无法核实最后两根 1 分钟收盘价。"
        else:
            check = f"**{price(item['penultimate'])} → {price(last)}**\n{check}"
    card.add_field(
        name=f"5 分钟判定 · 看 {fourth:%H:%M} 和 {finish:%H:%M} 的 1 分钟收盘价",
        value=check,
        inline=False,
    )
    if radar_link:
        card.add_field(name="盘面", value=f"[查看今日个股雷达]({radar_link})", inline=False)
    card.set_footer(text=f"AXIS · {trigger:%Y-%m-%d} · 按分钟收盘观察 · 不计战绩")
    return card
