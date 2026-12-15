"""Private channel checks shared by the simulation and the manually run historical preview."""

from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timedelta
from io import BytesIO
from math import fsum, isfinite

import discord

from app.bot.flow_cards import _et
from app.integrations.flow_quotes import ETF_FUTURES, SYMBOLS
from app.services.flow import EXIT_LABELS, OPTION_MULTIPLIER, ROUND_TRIP_FEE, restore_signal
from app.services.flow_strategy import _close
from app.services.flow_weighted import ACTIVE

# Keep the persisted channel ID. This room now tracks W1 alerts using the existing bars.
TRACKER = "flow_futures"
ROOMS = {
    "flow_market": "🧭・大盘看板",
    "flow_radar": "📡・突破雷达",
    "flow_futures": "📋・信号追踪",
    "flow_index_options": "⚡・指数与黄金",
    "flow_stock_options": "🎯・个股期权",
    "flow_research": "🧠・多周期研究",
    "flow_results": "🏆・交易战绩",
}


def private_room(guild: discord.Guild, ids: dict, key: str) -> discord.TextChannel:
    if guild.id != ids["guild_id"] or key not in ROOMS or key not in ids["channels"]:
        raise ValueError("Unexpected FLOW target")
    channel = guild.get_channel(ids["channels"][key])
    if (
        not isinstance(channel, discord.TextChannel)
        or channel.name != ROOMS[key]
        or channel.category_id != ids["categories"]["members"]
    ):
        raise ValueError("Unexpected FLOW channel " + key)
    manager, bot = (guild.get_role(ids["roles"][k]) for k in ("manager", "bot"))
    if manager is None or bot is None or bot not in guild.me.roles:
        raise PermissionError("Missing FLOW role")
    if any(
        channel.permissions_for(role).view_channel
        for role in guild.roles
        if role not in (manager, bot)
    ):
        raise PermissionError("FLOW exposed to another role " + key)
    for target, permissions in channel.overwrites.items():
        if permissions.view_channel and target.id not in {
            manager.id,
            bot.id,
            guild.owner_id,
            guild.me.id,
        }:
            raise PermissionError("Unexpected FLOW access " + key)
    p = channel.permissions_for(guild.me)
    if not (
        channel.permissions_for(manager).view_channel
        and p.view_channel
        and p.send_messages
        and p.read_message_history
        and p.embed_links
        and (not key.endswith("_options") or p.attach_files)
    ):
        raise PermissionError("Missing FLOW delivery permission " + key)
    return channel


def option_room(symbol: str) -> str:
    return "flow_index_options" if symbol in ETF_FUTURES else "flow_stock_options"


def _proxy_card(trade: dict, *, demo: bool, closed: bool) -> discord.Embed:
    signal = restore_signal(trade)
    symbol = trade["symbol"]
    direction = {"CALL": "看多", "PUT": "看空"}[signal.direction]
    mode = "内部测试 · 历史回放" if demo else "盘中跟踪 · ETF 方向模拟"
    action = "模拟离场" if closed else "模拟入场"
    entry = _et(datetime.fromisoformat(trade["entry_at"]))
    timeline = f"{entry:%H:%M} 入场"
    if closed:
        end = _et(datetime.fromisoformat(trade["exit_at"]))
        timeline += f" → {end:%H:%M} 离场 · {EXIT_LABELS[trade['reason']]}"
    else:
        timeline += f" · 最长观察 {signal.max_minutes} 分钟，收盘前结束"
    card = discord.Embed(
        title=f"{action}　{symbol} → {ETF_FUTURES[symbol]} {direction}",
        description=f"**{mode}** · {entry:%Y-%m-%d} ET\n{signal.reason}\n{timeline}",
        colour=0x70D5B6,
    )
    card.add_field(name=f"{symbol} 触发", value=f"${signal.reference:,.2f}")
    card.add_field(name=f"{symbol} 目标", value=f"${signal.target:,.2f}")
    card.add_field(name=f"{symbol} 失效", value=f"${signal.stop:,.2f}")
    card.add_field(name="未选期权原因", value=trade["route_reason"], inline=False)
    card.set_footer(text="AXIS · 仅按 ETF 点位提示期货方向 · 无期货行情 · 非实盘")
    return card


def trade_card(trade: dict, *, demo: bool = False, closed: bool = False) -> discord.Embed:
    if trade.get("proxy"):
        return _proxy_card(trade, demo=demo, closed=closed)
    signal = restore_signal(trade)
    mode = "内部测试 · 历史回放" if demo else "盘中跟踪 · 期权模拟"
    action = "进出场复盘" if demo else "模拟离场" if closed else "模拟入场"
    value = trade.get("net") if closed else None
    entry = datetime.fromisoformat(trade["entry_at"])
    card = discord.Embed(
        title=f"{action}　{trade['contract']}",
        description=f"**{mode}** · {entry:%Y-%m-%d} ET\n{signal.reason}",
        colour=0xE98181 if value is not None and value < 0 else 0x70D5B6,
    )
    card.add_field(name="标的触发", value=f"${signal.reference:,.2f}")
    card.add_field(name="目标", value=f"${signal.target:,.2f}")
    card.add_field(name="失效", value=f"${signal.stop:,.2f}")
    line = f"{entry:%H:%M}　入场　**${trade['entry']:.2f}**"
    if closed and value is not None:
        end = datetime.fromisoformat(trade["exit_at"])
        line += f"\n{end:%H:%M}　离场　**${trade['exit']:.2f}** · {EXIT_LABELS[trade['reason']]}"
        line += f"\n净盈亏　**{value:+.2f} 美元**"
    elif closed and trade.get("unpriced"):
        line += f"\n{EXIT_LABELS[trade['reason']]} · 离场报价缺失，未计盈亏"
    elif closed:
        line += f"\n{EXIT_LABELS[trade['reason']]} · 等待有效买价，暂未计盈亏"
    else:
        line += f" · 最长 {signal.max_minutes} 分钟，收盘前退出"
    card.add_field(name="期权 · 1 张", value=line, inline=False)
    assumption = "决策后下一分钟首笔成交 · 单边滑点 1%" if demo else "按卖一入场、买一离场"
    card.set_footer(text=f"AXIS · {assumption} · 单边费用 $1 · 非实盘")
    return card


def tracking_card(day: date, state: dict, bars: dict, now: datetime, ids: dict) -> discord.Embed:
    """Only show actually delivered W1 alerts. Use the shared, closed underlying bars."""
    minute = _et(now).replace(second=0, microsecond=0)
    finished = bool(state.get("finished"))
    receipts = state.get("receipts", {})
    live = []
    ended = 0
    for index, trade in enumerate(state["trades"]):
        receipt = receipts.get(f"entry{index}")
        if trade.get("missed_entry") or not isinstance(receipt, int):
            continue
        if "exit_at" in trade or trade.get("unpriced"):
            ended += 1
        elif not finished:
            live.append((receipt, trade))
    moment = f"{day:%Y-%m-%d} 收盘" if finished else f"{minute:%Y-%m-%d %H:%M} ET"
    card = discord.Embed(
        title="AXIS · 信号追踪",
        description=(f"**W1 · 盘中模拟**　`{moment}`\n跟踪中 **{len(live)}**　已结束 **{ended}**"),
        colour=0x70D5B6,
    )
    if finished:
        card.description += "\n今日跟踪结束，详见交易战绩。"
    else:
        missing = [s for s in SYMBOLS if not bars.get(s) or _et(bars[s][-1].ts) != minute]
        card.description += f"　行情 {len(SYMBOLS) - len(missing)}/{len(SYMBOLS)}"
        if missing:
            card.description += "\n分钟线缺失 · " + "、".join(missing)
        if not live:
            card.description += "\n当前没有跟踪中的信号。"
    for receipt, trade in live:
        symbol = trade["symbol"]
        signal = restore_signal(trade)
        side = "看涨" if signal.direction == "CALL" else "看跌"
        label = f"{symbol} · 方向观察" if trade.get("proxy") else trade["contract"]
        latest = bars.get(symbol)
        last = latest[-1].close if latest and _et(latest[-1].ts) == minute else None
        price = f"${last:,.2f}" if last is not None else "—"
        end = _close(day)
        until = signal.ts + timedelta(minutes=signal.max_minutes)
        if end:
            until = min(until, end - timedelta(minutes=2))
        remaining = max(0, int((until - minute).total_seconds() // 60))
        status = "等待离场报价" if trade.get("reason") else f"剩余 {remaining} 分钟"
        line = f"标的 {price}　目标 ${signal.target:,.2f}　失效 ${signal.stop:,.2f}"
        ref = f"{signal.ts:%H:%M} 触发"
        room = ids.get("channels", {}).get(option_room(symbol))
        if room:
            ref = f"[{ref}](https://discord.com/channels/{ids['guild_id']}/{room}/{receipt})"
        if not trade.get("proxy"):
            ref += f"　期权入场 ${trade['entry']:.2f}"
        card.add_field(name=f"{label} · {side} · {status}", value=f"{line}\n{ref}", inline=False)
    card.set_footer(text="AXIS · 标的价格取最近已收盘的 1 分钟线 · 未向券商提交委托")
    return card


def daily_card(day: date, state: dict) -> discord.Embed:
    published = [t for t in state["trades"] if not t.get("missed_entry")]
    missed = len(state["trades"]) - len(published)
    options = [t for t in published if not t.get("proxy")]
    settled = [t for t in options if "net" in t]
    wins = sum(t["net"] > 0 for t in settled)
    rate = f"{wins / len(settled):.1%}" if settled else "—"
    amount = f"{sum(t['net'] for t in settled):+.2f} 美元" if settled else "—"
    missing = len(options) - len(settled)
    card = discord.Embed(
        title=f"日内模拟复盘 · {day:%Y-%m-%d}",
        description=(
            f"期权净额 **{amount}** · 胜率 {rate}\n已计 {len(settled)} 笔 · 未定价 {missing} 笔"
            f" · 报价筛除 {state.get('skipped', 0)} 次"
            f"\n已检查 {state['observed']}/{state['expected']} 分钟"
            f" · 行情不完整 {state.get('incomplete', 0)} 分钟"
        ),
        colour=0x70D5B6,
    )
    if state.get("rule") == ACTIVE.key:
        card.description += f"\n{ACTIVE.label}"
    if missed:
        card.description += f"\n未投递入场 {missed} 次，已从战绩中排除"
    if state.get("skip_reasons"):
        card.description += "\n" + " · ".join(
            f"{name} {number}" for name, number in sorted(state["skip_reasons"].items())
        )
    for key in ("flow_index_options", "flow_stock_options"):
        rows = []
        for t in options:
            if option_room(t["symbol"]) != key:
                continue
            net = f"{t['net']:+.2f}" if "net" in t else "未定价"
            rows.append(f"{t['contract']}　{net} · {EXIT_LABELS[t['reason']]}")
        if rows:
            card.add_field(name=ROOMS[key], value="\n".join(rows), inline=False)
    outcomes = Counter(t["reason"] for t in published if t.get("proxy"))
    if outcomes:
        card.add_field(
            name=f"ETF 方向提示 · {outcomes.total()} 次 · 不计入期权战绩",
            value=(
                f"触及目标 {outcomes['TP']} 次 · 失效 {outcomes['SL']} 次\n"
                f"到时或收盘 {outcomes['TIME'] + outcomes['CLOSE']} 次"
                f" · 数据中断 {outcomes['GAP']} 次"
            ),
            inline=False,
        )
    card.set_footer(text="AXIS · 期权模拟 1 张 · 按买卖盘计价 · 双边费用合计 $2 · 不计入实盘")
    return card


_TREND_LABEL = "区间突破动量 · 期权模拟"
_TREND_FOOTER = (
    f"AXIS · 每笔 1 张 · 往返费用 ${ROUND_TRIP_FEE:g} · 净收益率按入场权利金计算 · 未向券商下单"
)


def _trend_priced(trade: dict) -> bool:
    return (
        not trade.get("unpriced")
        and bool(trade.get("exit_at"))
        and all(
            value is not None and isfinite(value)
            for value in (trade.get("entry"), trade.get("exit"), trade.get("net"))
        )
        and trade["entry"] > 0
        and trade["exit"] > 0
    )


def _trend_pnl(trade: dict) -> str:
    # The ledger already deducts the round-trip fee. Do not charge it twice.
    net = trade["net"]
    rate = net / (OPTION_MULTIPLIER * trade["entry"])
    return f"{net:+,.2f} 美元 · {rate:+.2%}"


def trend_trade_card(trade: dict, *, closed: bool = False) -> discord.Embed:
    """One option on actual quotes, with the price and outcome before the signal details."""
    if trade.get("proxy"):
        raise ValueError("Trend requires an option quote")
    signal = restore_signal(trade)
    entry = _et(datetime.fromisoformat(trade["entry_at"]))
    priced = closed and _trend_priced(trade)
    action = "模拟入场"
    line = f"1 张 · 卖一 **${trade['entry']:.2f}** · {entry:%H:%M:%S} ET"
    if closed:
        if priced:
            action = "模拟离场"
            end = _et(datetime.fromisoformat(trade["exit_at"]))
            line = (
                f"1 张 · 买一 **${trade['exit']:.2f}** · {end:%H:%M:%S} ET\n"
                f"净盈亏 **{_trend_pnl(trade)}**"
            )
        elif trade.get("unpriced"):
            action, line = "离场未定价", "离场时未取得有效买价，未计盈亏"
        else:
            action, line = "等待离场", "等待有效买价，暂未计盈亏"
        reason = EXIT_LABELS[trade["reason"]]
        if trade.get("trigger"):
            stamp = _et(datetime.fromisoformat(trade["trigger"]))
            reason = f"{stamp:%H:%M} {reason}"
        line += f"\n{entry:%H:%M:%S} 卖一入场 ${trade['entry']:.2f} · {reason}"
    else:
        line += f"\n最长持有 {signal.max_minutes} 分钟，收盘前退出"
    card = discord.Embed(
        title=f"{action} · {trade['contract']}",
        description=f"{line}\n{_TREND_LABEL} · {entry:%Y-%m-%d}",
        colour=0xE98181 if priced and trade["net"] < 0 else 0x70D5B6,
    )
    reason = signal.reason.removeprefix("W1 · 区间突破 · ")
    card.add_field(
        name=f"{_et(signal.ts):%H:%M} 触发 · {trade['symbol']} ${signal.reference:,.2f}",
        value=f"标的目标 ${signal.target:,.2f} · 失效位 ${signal.stop:,.2f}\n{reason}",
        inline=False,
    )
    card.set_footer(text=_TREND_FOOTER)
    return card


def trend_daily_card(day: date, state: dict) -> discord.Embed:
    """Only price delivered option entries from the separate trend ledger."""
    receipts = state.get("receipts", {})
    settled = []
    missed = missing = 0
    for index, trade in enumerate(state.get("trades", [])):
        if trade.get("proxy"):
            continue
        receipt = receipts.get(f"entry{index}")
        if trade.get("missed_entry") or type(receipt) is not int or receipt <= 0:
            missed += 1
        elif _trend_priced(trade):
            settled.append(trade)
        else:
            missing += 1

    count = len(settled)
    wins = sum(t["net"] > 0 for t in settled)
    losses = sum(t["net"] < 0 for t in settled)
    total = fsum(t["net"] for t in settled)
    amount = f"{total:+,.2f} 美元" if count else "—"
    rate = f"{wins / count:.1%}" if count else "—"
    card = discord.Embed(
        title=f"{_TREND_LABEL} · 收盘",
        description=(
            f"净盈亏 **{amount}** · 胜率 **{rate}**\n"
            f"已计 {count} 笔 · {wins} 胜 {losses} 负 {count - wins - losses} 平\n"
            f"{day:%Y-%m-%d} ET · 卖一入场，买一离场"
        ),
        colour=0xE98181 if total < 0 else 0x70D5B6,
    )
    # Keep every block short enough for a mobile screen and Discord's field limit.
    for start in range(0, count, 6):
        rows = []
        for t in settled[start : start + 6]:
            opened = _et(datetime.fromisoformat(t["entry_at"]))
            ended = _et(datetime.fromisoformat(t["exit_at"]))
            rows.append(
                f"**{t['contract']}** · {opened:%H:%M}–{ended:%H:%M}\n"
                f"${t['entry']:.2f} → ${t['exit']:.2f} · {_trend_pnl(t)}"
            )
        card.add_field(
            name=f"交易明细 {start + 1}–{start + len(rows)}",
            value="\n\n".join(rows),
            inline=False,
        )
    details = (
        f"已检查 {state.get('observed', '—')}/{state.get('expected', '—')} 分钟"
        f" · 行情不完整 {state.get('incomplete', 0)} 分钟\n"
        f"未投递入场 {missed} 笔 · 未定价 {missing} 笔 · 报价筛除 {state.get('skipped', 0)} 次"
    )
    if state.get("errors"):
        details += f"\n策略计算异常 {state['errors']} 分钟"
    if state.get("skip_reasons"):
        details += "\n" + " · ".join(
            f"{name} {number}" for name, number in sorted(state["skip_reasons"].items())
        )
    card.add_field(name="行情与筛选", value=details, inline=False)
    card.set_footer(text=_TREND_FOOTER)
    return card


async def owner_dm(bot: discord.Client, guild_id: int, owner_id: int) -> discord.DMChannel:
    """Never use a guild channel as fallback. Administrators can see private guild rooms."""
    guild = bot.get_guild(guild_id)
    if not owner_id or not guild or guild.id != guild_id or guild.owner_id != owner_id:
        raise PermissionError("FLOW owner mismatch")
    channel = await bot.create_dm(discord.Object(id=owner_id))
    if (
        not isinstance(channel, discord.DMChannel)
        or not bot.user
        or channel.me.id != bot.user.id
        or len(channel.recipients) != 1
        or channel.recipients[0].id != owner_id
        or channel.recipients[0].bot
        or guild.owner_id != owner_id
    ):
        raise PermissionError("Invalid FLOW DM recipient")
    return channel


async def find_delivery(
    channel: discord.TextChannel | discord.DMChannel, card: discord.Embed
) -> discord.Message | None:
    """Recover an acknowledged send after a lost database commit, without posting again."""
    sender = channel.me if isinstance(channel, discord.DMChannel) else channel.guild.me
    async for old in channel.history(limit=40):
        if (
            old.author.id == sender.id
            and old.embeds
            and old.embeds[0].title == card.title
            and old.embeds[0].description == card.description
            and old.embeds[0].to_dict().get("fields") == card.to_dict().get("fields")
        ):
            return old
    return None


async def deliver(
    channel: discord.TextChannel | discord.DMChannel,
    card: discord.Embed,
    *,
    image: bytes | None = None,
    existing: int | None = None,
    silent: bool = False,
) -> discord.Message:
    """Edit dashboards in place. Reconcile a lost receipt before creating a new message."""
    if existing:
        return await channel.get_partial_message(existing).edit(embed=card)
    if matched := await find_delivery(channel, card):
        return matched
    options = {"silent": True} if silent else {}
    if image:
        card.set_image(url="attachment://axis.png")
        return await channel.send(
            embed=card,
            file=discord.File(BytesIO(image), "axis.png"),
            allowed_mentions=discord.AllowedMentions.none(),
            **options,
        )
    return await channel.send(
        embed=card, allowed_mentions=discord.AllowedMentions.none(), **options
    )
