"""Private channel checks shared by the simulation and the manually run historical preview."""

from __future__ import annotations

import re
from collections import Counter
from datetime import date, datetime, timedelta
from decimal import Decimal
from io import BytesIO
from math import isfinite

import discord

from app.bot.flow_cards import _et, _price
from app.integrations.flow_quotes import ETF_FUTURES
from app.integrations.flow_spxw import MAX_DELTA_DIFFERENCE
from app.services.flow import DYNAMIC_HOLD, EQUITY_RULE, EXIT_LABELS, MULTI_RULES, restore_signal
from app.services.flow_plan import POLICIES
from app.services.flow_strategy import Signal, _close
from app.services.flow_universe import live_symbols

# Channel strategies share the existing tracker ID and underlying minute bars.
TRACKER = "flow_futures"
_MULTI = "多周期突破"
_EQUITY_MULTI = "个股多周期突破"
_MOMENTUM = "区间突破动量"
_SHARED = "开盘首破 + 区间突破动量 · 同一信号"
_PLAN_NOTICE = "行情参考价与策略计划数量均不代表实际成交"
ROOMS = {
    "flow_market": "🧭・市场脉搏",
    TRACKER: "⚡・交易信号",
    "flow_radar": "📡・个股雷达",
}


def _multi(trade: dict) -> bool:
    # Classify by the frozen rule, never by today's universe or activation time.
    return trade.get("entry_rule") in MULTI_RULES


def _quote_scope(trade: dict) -> str:
    # Keep the disclosure outside the body used to recover historical receipts.
    scope = "计划仅适用 SPY" if trade.get("spxw") else "仅行情提醒"
    return f"{scope} · {_PLAN_NOTICE}" if _multi(trade) else scope


def _shadow(trade: dict) -> bool:
    return bool(trade.get("opening_shadow") or trade.get("etf_shadow"))


def _require_visible(trade: dict) -> None:
    if _shadow(trade):
        raise ValueError("Shadow trades cannot be published")


def _strategy(trade: dict, default: str, shared: bool = False) -> str:
    if _multi(trade):
        return _EQUITY_MULTI if trade["entry_rule"] == EQUITY_RULE else _MULTI
    return _SHARED if shared else default


def private_room(guild: discord.Guild, ids: dict, key: str) -> discord.TextChannel:
    if key not in ROOMS:
        raise ValueError("Unexpected FLOW target")
    return private_channel(guild, ids, key, ROOMS[key])


def private_channel(
    guild: discord.Guild, ids: dict, key: str, name: str, *, require_files: bool = True
) -> discord.TextChannel:
    """Check the mapped room and its effective visibility immediately before delivery."""
    if guild.id != ids["guild_id"] or key not in ids["channels"]:
        raise ValueError("Unexpected FLOW target")
    channel = guild.get_channel(ids["channels"][key])
    if (
        not isinstance(channel, discord.TextChannel)
        or channel.name != name
        or channel.category_id != ids["categories"]["lab" if key == "moomoo_trading" else "members"]
    ):
        raise ValueError("Unexpected FLOW channel " + key)
    manager, bot = (guild.get_role(ids["roles"][k]) for k in ("manager", "bot"))
    if manager is None or bot is None or bot not in guild.me.roles:
        raise PermissionError("Missing FLOW role")
    # Manager may view the research rooms, never the owner's brokerage records.
    # permissions_for also catches guild-wide Administrator bypassing local denies.
    account = key in {"one_k_challenge", "moomoo_trading"}
    if account and (not bot.is_bot_managed() or bot.tags.bot_id != guild.me.id):
        raise PermissionError("Unverified account mirror bot role")
    allowed_roles = (bot,) if account else (manager, bot)
    if any(
        channel.permissions_for(role).view_channel
        for role in guild.roles
        if role not in allowed_roles
    ):
        raise PermissionError("FLOW exposed to another role " + key)
    allowed_targets = {guild.owner_id, guild.me.id, *(role.id for role in allowed_roles)}
    for target, permissions in channel.overwrites.items():
        if permissions.view_channel and target.id not in allowed_targets:
            raise PermissionError("Unexpected FLOW access " + key)
    p = channel.permissions_for(guild.me)
    if not (
        (account or channel.permissions_for(manager).view_channel)
        and p.view_channel
        and p.send_messages
        and p.read_message_history
        and p.embed_links
        and (not require_files or p.attach_files)
    ):
        raise PermissionError("Missing FLOW delivery permission " + key)
    return channel


def option_room(symbol: str) -> str:
    """All option lifecycle events use the same private room, regardless of asset."""
    return TRACKER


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


def quote_change(trade: dict) -> float | None:
    """Change from the observed ask to the observed bid, with no fill assumption."""
    if _shadow(trade) or trade.get("unpriced") or not trade.get("exit_at") or trade.get("proxy"):
        return None
    start, end = trade.get("entry"), trade.get("exit")
    if not all(type(v) in (int, float) and isfinite(v) and v > 0 for v in (start, end)):
        return None
    return (end - start) / start


def _premium(ask: float, qty: int) -> Decimal:
    return Decimal(str(ask)) * qty * 100


def _last_exit(day: date) -> datetime | None:
    close = _close(day)
    return close - timedelta(minutes=2) if close else None


def _limit_text(end: datetime | None) -> str:
    return f"最晚 {end:%H:%M} ET 离场" if end else "最晚收盘前 2 分钟离场"


def _continuation(trade: dict, signal: Signal) -> str:
    test = "高于" if signal.direction == "CALL" else "低于"
    boundary = _price(trade.get("breakout_level", signal.reference))
    return f"期权买一高于均价，且标的 1 分钟收盘价{test} {boundary}"


def spxw_line(item: dict, *, compact: bool = False) -> str:
    """Render the frozen Delta comparison without touching the original SPY plan."""
    if "spxw" not in item or item.get("proxy") or _shadow(item):
        return ""
    # LOTTO has no symbol field. Its contract key must identify SPY unambiguously.
    if "symbol" in item:
        if item["symbol"] != "SPY":
            return ""
    elif not re.fullmatch(r"US\.SPY[0-9]{6}[CP][0-9]+", str(item.get("code"))):
        return ""
    missing = "" if compact else "SPXW 暂无可靠匹配"
    match = item["spxw"]
    if not isinstance(match, dict):
        return missing
    contract = match.get("contract")
    if not isinstance(contract, str) or not contract.startswith("SPXW "):
        return missing
    spy, delta, bid, ask = (match.get(k) for k in ("spy_delta", "delta", "bid", "ask"))
    if (
        not all(type(v) in (int, float) and isfinite(v) for v in (spy, delta, bid, ask))
        or not 0 < bid <= ask
        or not 0 < abs(spy) <= 1
        or not 0 < abs(delta) <= 1
        or spy * delta <= 0
        or abs(spy - delta) > MAX_DELTA_DIFFERENCE + 1e-12
    ):
        return missing
    try:
        stamp = datetime.fromisoformat(match.get("quote_at"))
        if stamp.tzinfo is None:
            return missing
        stamp = _et(stamp)
    except (TypeError, ValueError, OverflowError):
        return missing
    if compact:
        return f"**{contract}** · Δ 近似参考"
    return (
        f"**{contract}** · Δ 近似 {spy:.2f} → {delta:.2f}\n"
        f"{stamp:%H:%M:%S} ET 买一 ${bid:.2f} · 卖一 ${ask:.2f} · 仅对照"
    )


def _option_notice(trade: dict, strategy: str, closed: bool, shared: bool) -> discord.Embed:
    signal = restore_signal(trade)
    dynamic = trade.get("hold_rule") == DYNAMIC_HOLD
    start = _et(datetime.fromisoformat(trade["entry_at"]))
    change = quote_change(trade) if closed else None
    price = trade["entry"]
    direction = "看涨" if signal.direction == "CALL" else "看跌"
    if not closed:
        action = "入场"
        line = f"**${price:.2f}** · {direction} · {start:%H:%M} ET"
    elif change is not None:
        action = "离场"
        end = _et(datetime.fromisoformat(trade["exit_at"]))
        line = (
            f"**${price:.2f} → ${trade['exit']:.2f}**　**{change:+.2%}**\n"
            f"{EXIT_LABELS[trade['reason']]} · {end:%H:%M} ET"
        )
    else:
        action = "离场 · 缺报价" if trade.get("unpriced") else "离场 · 等待报价"
        status = "缺少有效买价，不计涨跌" if trade.get("unpriced") else "等待有效买价"
        line = f"{EXIT_LABELS[trade['reason']]} · {status}\n入场参考 ${price:.2f}"
    plan = trade.get("plan")
    policy = POLICIES.get(plan.get("policy")) if plan else None
    protected = policy and policy.limit_add
    if plan and not closed:
        # Reconstruct the original notice even after the plan has changed. Discord
        # receipt recovery compares these exact fields with the published message.
        initial_cost = _premium(price, plan["qty"])
        if "entry_target" in plan:
            initial_sl = plan["initial_sl"] if protected else price * 0.8
            line += f"\n首笔目标 ${plan['entry_target']:,.2f} · 初始 SL ${initial_sl:.2f}"
            if protected:
                line += f"（−{policy.initial_loss}%）"
            line += f"\n计划 {plan['qty']} 张 · 权利金 ${initial_cost:,.2f}"
            if plan.get("conditional"):
                line += "\n条件提醒 · 按基础目标估算，请核对张数"
        else:
            line += f"\n计划 {plan['qty']} 张 · ${initial_cost:,.2f} · SL ${price * 0.8:.2f}"
    elif plan and closed and change is not None:
        line += " · 剩余全部退出"
    if reference := spxw_line(trade, compact=closed):
        line += f"\n\n{reference}"
    card = discord.Embed(
        title=f"{action} · {trade['contract']}",
        description=line,
        colour=0xE98181 if change is not None and change < 0 else 0x70D5B6,
    )
    strategy = _strategy(trade, strategy, shared)
    ticker = trade["symbol"]
    early = trade.get("entry_timing") == "warning_v2"
    trigger_label = (
        f"{_et(signal.ts):%H:%M} " + ("预警触发" if early else "确认") if _multi(trade) else "触发"
    )
    summary = (
        f"{ticker} {trigger_label} ${signal.reference:,.2f} · 目标 ${signal.target:,.2f}"
        f" · 失效 ${signal.stop:,.2f}"
    )
    if _multi(trade):
        trigger = _et(datetime.fromisoformat(trade["etf_trigger"]))
        move = "突破" if signal.direction == "CALL" else "跌破"
        level = f"${trade['breakout_level']:,.2f}"
        # Live reasons include the warning minute, original level, score and 15m bias.
        detail = signal.reason
        if level not in detail:
            detail = (
                f"{trigger:%H:%M} 预警 · {move} {level} · 量比 {trade['rvol']:.2f} 倍\n"
                + ("5 分钟方向一致 · 1 分钟放量触发" if early
                   else "5 分钟方向不变 · 3 分钟收盘确认")
            )
        detail = f"{trigger:%Y-%m-%d} {detail}"
    else:
        detail = signal.reason
        for prefix in ("W1 · 开盘区间首破 · ", "W1 · 区间突破 · "):
            detail = detail.removeprefix(prefix)
    times = f"{start:%H:%M:%S} 卖一"
    review = None
    if change is not None:
        times += f" → {end:%H:%M:%S} 买一"
    elif not dynamic:
        times += f" · 最长跟踪 {signal.max_minutes} 分钟"
    elif not closed:
        check = _et(signal.ts) + timedelta(minutes=signal.max_minutes)
        cutoff = _last_exit(start.date())
        if not cutoff or check < cutoff:
            review = f"第 {signal.max_minutes} 分钟起每分钟复核"
            times += f" · {check:%H:%M} 复核"
        times += f" · {_limit_text(cutoff)}"
    if plan and not closed:
        if protected:
            summary += "（触及即提醒离场）"
        summary += f"\n期权 TP1 ${price * 1.2:.2f} · TP2 ${price * 1.4:.2f}"
        if protected:
            trigger = "浮盈达 10% 或通过复核" if review else "浮盈达 10%"
            summary += f"\n{trigger}启动移动 SL · 最高买一 × 85%，只升不降"
        if review:
            summary += f"\n{review}。{_continuation(trade, signal)} 才继续跟踪。"
        if dynamic:
            summary += "\nTP1 后取消限时，标的目标仅供参考。余仓跟踪移动 SL 和趋势。"
        if "total_target" in plan:
            if protected and plan.get("allow_add"):
                summary += f"\n顺势加仓一次 · 合计目标 ${plan['total_target']:,.2f}"
                summary += "\n追加权利金不超过首笔，SL 至少为新均价的 90%"
            elif plan.get("allow_add"):
                summary += f"\n顺势加仓后合计目标 ${plan['total_target']:,.2f}"
            else:
                summary += "\n仅首笔 · 不加仓"
    if not closed and (context := trade.get("opening")):
        at = datetime.fromisoformat(context["asof"])
        detail += f"\n开盘结构 · {at:%H:%M} · {context['headline']}"
    if not closed and trade.get("selection_note"):
        detail += f"\n选约 · {trade['selection_note']}"
    if plan and closed:
        summary += f"\n参考均价 ${plan['basis']:.2f} · 最后 SL ${plan['sl']:.2f}"
        if dynamic and trade["reason"] == "HOLD_WEAK":
            if note := trade.get("hold_note"):
                summary += f"\n复核未通过 · {note}"
            else:
                summary += f"\n继续跟踪需满足 · {_continuation(trade, signal)}"
    card.add_field(name=strategy, value=f"{summary}\n{detail}", inline=False)
    card.set_footer(text=f"AXIS · {start:%m/%d} ET · {times} · {_quote_scope(trade)}")
    return card


def trade_card(
    trade: dict, *, demo: bool = False, closed: bool = False, shared: bool = False
) -> discord.Embed:
    _require_visible(trade)
    if trade.get("proxy"):
        return _proxy_card(trade, demo=demo, closed=closed)
    if demo:
        return _replay_card(trade, closed=closed)
    return _option_notice(trade, "开盘首破", closed, shared)


def trend_trade_card(trade: dict, *, closed: bool = False, shared: bool = False) -> discord.Embed:
    _require_visible(trade)
    if trade.get("proxy"):
        raise ValueError("Trend requires an option quote")
    return _option_notice(trade, _MOMENTUM, closed, shared)


def plan_card(trade: dict, event: dict, *, trend: bool, shared: bool) -> discord.Embed:
    """Signal adjustments refer to a plan, never to account positions or fills."""
    _require_visible(trade)
    stamp = _et(datetime.fromisoformat(event["at"]))
    qty = event["qty"]
    action = event["action"]
    if action == "ADD":
        title = f"加仓提醒 · {trade['contract']}"
        line = f"参考卖一 **${event['price']:.2f}** · 计划加 {qty} 张"
        plan = trade["plan"]
        total = _premium(trade["entry"], plan["qty"]) + _premium(event["price"], qty)
        line += f"\n计划合计 {event['remaining']} 张 · 权利金 ${total:,.2f}"
        line += "\n"
        if "total_target" in plan:
            line += f"合计目标 ${plan['total_target']:,.2f} · "
        line += f"**SL → ${event['sl']:.2f}**"
    else:
        title = f"{action} · {trade['contract']}"
        change = f"计划减 {qty} 张" if qty else "仅上调 SL"
        if not qty and trade.get("hold_rule") == DYNAMIC_HOLD:
            change = "保留余仓 · 更新 SL"
        line = f"参考买一 **${event['price']:.2f}** · {change}"
        line += f"\n**SL → ${event['sl']:.2f}** · 计划余 {event['remaining']} 张"
    if reference := spxw_line(trade, compact=True):
        line += f"\n{reference}"
    card = discord.Embed(title=title, description=line, colour=0x70D5B6)
    label = _strategy(trade, _MOMENTUM if trend else "开盘首破", shared)
    detail = f"参考均价 ${event['basis']:.2f}"
    if action == "ADD":
        detail += " · 不再加仓"
        detail += f"\n新 TP1 ${event['basis'] * 1.2:.2f} · TP2 ${event['basis'] * 1.4:.2f}"
        if plan.get("conditional"):
            detail += "\n条件提醒 · 未加仓时沿用原计划"
    elif action == "TP2":
        detail += " · 最高买一回撤 15% 提醒离场"
    elif (trade.get("plan") or {}).get("policy") in {"risk20", "risk30", "confirm20"}:
        detail += " · SL 不低于参考均价"
    else:
        detail += " · SL 上移至参考均价"
    if trade.get("hold_rule") == DYNAMIC_HOLD and action in ("TP1", "TP2"):
        text = "余仓取消限时" if action == "TP1" else "保留尾仓"
        detail += f"\n{text} · {_limit_text(_last_exit(stamp.date()))}"
        detail += "\n触及 SL 或连续两根 1 分钟线收回突破位内，提醒离场。"
    if _multi(trade):
        detail += f"\n{stamp:%Y-%m-%d %H:%M:%S} ET"
    card.add_field(name=label, value=detail, inline=False)
    card.set_footer(text=f"AXIS · {stamp:%m/%d %H:%M:%S} ET · {_quote_scope(trade)}")
    return card


def _replay_card(trade: dict, *, closed: bool) -> discord.Embed:
    """Historical scripts only. Live notifications never use replay P&L."""
    signal = restore_signal(trade)
    mode = "内部测试 · 历史回放"
    action = "模拟离场" if closed else "模拟入场"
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
    assumption = "决策后下一分钟首笔成交 · 单边滑点 1%"
    card.set_footer(text=f"AXIS · {assumption} · 单边费用 $1 · 非实盘")
    return card


def _tracking_status(trade: dict, signal: Signal, minute: datetime, end: datetime | None) -> str:
    if trade.get("reason"):
        return "等待离场报价"
    review = signal.ts + timedelta(minutes=signal.max_minutes)
    if trade.get("hold_rule") == DYNAMIC_HOLD:
        stage = trade["plan"]["stage"]
        if stage >= 1:
            return "TP2 · 尾仓跟踪" if stage >= 2 else "TP1 · 余仓跟踪"
        if trade.get("extended_at"):
            return "已延长 · 每分钟复核"
        if not end or review < end:
            remaining = int((review - minute).total_seconds() // 60)
            return f"{remaining} 分钟后复核" if remaining > 0 else "等待复核"
    until = min(review, end) if end else review
    remaining = max(0, int((until - minute).total_seconds() // 60))
    return f"剩余 {remaining} 分钟"


def tracking_card(day: date, state: dict, bars: dict, now: datetime, ids: dict) -> discord.Embed:
    """Count delivered channel entries independently, even for the same option."""
    minute = _et(now).replace(second=0, microsecond=0)
    finished = bool(state.get("finished"))
    books = [("开盘首破", state)]
    trend = state.get("trend")
    if trend and trend.get("delivery") == "channels" and "owner_id" not in trend:
        books.append((_MOMENTUM, trend))
    live = []
    active = Counter()
    watch = state.get("etf_watch", {})
    if watch.get("live_since"):
        active[_MULTI] = 0
    if watch.get("equity_since"):
        active[_EQUITY_MULTI] = 0
    else:
        active.update({name: 0 for name, _ in books})
    ended = Counter()
    for default, book in books:
        receipts = book.get("receipts", {})
        for index, trade in enumerate(book.get("trades", [])):
            if _shadow(trade):
                continue
            receipt = receipts.get(f"entry{index}")
            if trade.get("missed_entry") or type(receipt) is not int or receipt <= 0:
                continue
            strategy = _strategy(trade, default)
            active.setdefault(strategy, 0)
            if "exit_at" in trade or trade.get("unpriced"):
                ended[strategy] += 1
            elif not finished and not book.get("finished"):
                active[strategy] += 1
                live.append((strategy, receipt, trade))
    labels = {_MULTI: f"ETF {_MULTI}"} if _EQUITY_MULTI in active else {}
    summary = [
        f"**{labels.get(name, name)}**　跟踪中 **{count}**　已结束 **{ended[name]}**"
        for name, count in active.items()
    ]
    moment = f"{day:%Y-%m-%d} 收盘" if finished else f"{minute:%Y-%m-%d %H:%M} ET"
    card = discord.Embed(
        title="AXIS · 交易信号",
        description=f"行情提醒 · `{moment}`",
        colour=0x70D5B6,
    )
    if not finished:
        symbols = live_symbols()
        missing = [s for s in symbols if not bars.get(s) or _et(bars[s][-1].ts) != minute]
        total = len(symbols)
        card.description += f"　行情 {total - len(missing)}/{total}"
        if missing:
            card.description += "\n分钟线缺失 · " + "、".join(missing)
    card.description += "\n" + "\n".join(summary)
    if finished:
        card.description += "\n今日跟踪结束，收盘复盘见本频道。"
    compact: dict[str, list[str]] = {}
    cutoff = _last_exit(day) if live else None
    legacy_receipts = Counter(receipt for _, receipt, trade in live if not _multi(trade))
    for strategy, receipt, trade in live:
        if not _multi(trade) and legacy_receipts[receipt] > 1:
            if strategy == _MOMENTUM:
                continue
            strategy = _SHARED
        strategy = labels.get(strategy, strategy)
        symbol = trade["symbol"]
        signal = restore_signal(trade)
        side = "看涨" if signal.direction == "CALL" else "看跌"
        label = f"{symbol} · 方向观察" if trade.get("proxy") else trade["contract"]
        latest = bars.get(symbol)
        last = latest[-1].close if latest and _et(latest[-1].ts) == minute else None
        price = f"${last:,.2f}" if last is not None else "—"
        status = _tracking_status(trade, signal, minute, cutoff)
        dynamic = trade.get("hold_rule") == DYNAMIC_HOLD
        goal = "参考位" if dynamic and trade["plan"]["stage"] >= 1 else "目标"
        line = f"标的 {price}　{goal} ${signal.target:,.2f}　失效 ${signal.stop:,.2f}"
        delayed = _multi(trade) and trade.get("entry_timing") != "warning_v2"
        ref = f"{signal.ts:%H:%M} " + ("确认" if delayed else "触发")
        room = trade.get("entry_channel_id") or ids.get("channels", {}).get(TRACKER)
        if room:
            ref = f"[{ref}](https://discord.com/channels/{ids['guild_id']}/{room}/{receipt})"
        if not trade.get("proxy"):
            ref += f"　期权卖一 ${trade['entry']:.2f}"
        if plan := trade.get("plan"):
            trailing = plan.get("trail_active")
            label_sl = "移动 SL" if trailing else "SL"
            ref += f"\n计划余 {plan['remaining']} 张 · {label_sl} ${plan['sl']:.2f}"
            if dynamic and not trade.get("reason"):
                ref += f" · 参考均价 ${plan['basis']:.2f}"
                if plan["stage"] >= 1:
                    ref += f"\n{_limit_text(cutoff)}"
                elif trade.get("extended_at"):
                    ref += f"\n续持要求 · {_continuation(trade, signal)}"
        if reference := spxw_line(trade, compact=True):
            ref += f"\n{reference}"
        card.add_field(
            name=f"{strategy} · {label} · {side} · {status}", value=f"{line}\n{ref}", inline=False
        )
        compact.setdefault(strategy, []).append(f"{label} · {side} · 标的 {price} · {status}")
    card.set_footer(text=f"AXIS · 标的价格取最近已收盘的 1 分钟线 · {_PLAN_NOTICE}")
    # A broad move can trigger entries across the whole universe.
    if len(card.fields) > 25 or len(card) > 5950:
        card.clear_fields()
        card.description += "\n跟踪项目较多，目标与风控详见各自入场卡。"
        for name, rows in compact.items():
            for start in range(0, len(rows), 8):
                card.add_field(name=name, value="\n".join(rows[start : start + 8]), inline=False)
    return card


def _daily_rows(card: discord.Embed, groups: dict[str, list[tuple[str, str]]]) -> None:
    """Include all contracts on a busy day, reserving room for the coverage fields."""
    for column, size, separator in ((0, 6, "\n\n"), (1, 10, "\n")):
        pages = []
        for name, rows in groups.items():
            for start in range(0, len(rows), size):
                page = f" · 第 {start // size + 1} 页" if len(rows) > size else ""
                value = separator.join(row[column] for row in rows[start : start + size])
                pages.append((name + page, value))
        if (
            len(card.fields) + len(pages) <= 25
            and len(card) + sum(len(k) + len(v) for k, v in pages) <= 5950
            and all(len(value) <= 1024 for _, value in pages)
        ):
            for index, (name, value) in enumerate(pages):
                card.insert_field_at(index, name=name, value=value, inline=False)
            return
    # A restored ledger may exceed the current universe or per-symbol limits.
    for name, rows in reversed(groups.items()):
        if rows:
            card.insert_field_at(
                0, name=name, value=f"已计 {len(rows)} 笔，明细见离场卡", inline=False
            )


def _quote_daily_card(
    day: date, state: dict, strategy: str, *, include_proxy: bool = False, watch: dict | None = None
) -> discord.Embed:
    """Use only delivered, fully priced signals from this strategy's own ledger."""
    receipts = state.get("receipts", {})
    by_asset: dict[str, list[tuple[str, str]]] = {
        _MULTI: [],
        _EQUITY_MULTI: [],
        "🧭 ETF 期权": [],
        "🎯 个股期权": [],
    }
    strategies = set()
    outcomes = Counter()
    missed = missing = up = down = flat = 0
    for index, trade in enumerate(state.get("trades", [])):
        if _shadow(trade):
            continue
        name = _strategy(trade, strategy)
        strategies.add(name)
        receipt = receipts.get(f"entry{index}")
        delivered = not trade.get("missed_entry") and type(receipt) is int and receipt > 0
        if trade.get("proxy"):
            if include_proxy and delivered and trade.get("reason") in EXIT_LABELS:
                outcomes[trade["reason"]] += 1
            continue
        if not delivered:
            missed += 1
            continue
        change = quote_change(trade)
        if change is None:
            missing += 1
            continue
        try:
            ended = _et(datetime.fromisoformat(trade["exit_at"]))
            opened = (
                _et(datetime.fromisoformat(trade["entry_at"])) if trade.get("entry_at") else None
            )
        except (TypeError, ValueError):
            missing += 1
            continue
        if ended.date() != day or (opened and (opened.date() != day or opened > ended)):
            missing += 1
            continue
        if change > 0:
            up += 1
        elif change < 0:
            down += 1
        else:
            flat += 1
        times = f"{opened:%H:%M}–{ended:%H:%M}" if opened else f"{ended:%H:%M} 离场"
        percent = f"{change:+.2%}" if change else "0.00%"
        if _multi(trade):
            group = name
        else:
            group = "🧭 ETF 期权" if trade["symbol"] in ETF_FUTURES else "🎯 个股期权"
        by_asset[group].append(
            (
                f"**{trade['contract']}** · {times}\n"
                f"${trade['entry']:.2f} → ${trade['exit']:.2f} · {percent}",
                f"{trade['contract']} · {times} · {percent}",
            )
        )

    count = up + down + flat
    rate = f"{up / count:.1%}" if count else "—"
    # Match historical field names when recovering a pre-switch daily receipt.
    expanded = _EQUITY_MULTI in strategies or bool(watch and watch.get("equity_since"))
    labels = {
        _MULTI: f"🧭 ETF {_MULTI}" if expanded else f"🧭 {_MULTI}",
        _EQUITY_MULTI: f"🎯 {_EQUITY_MULTI}",
    }
    legacy = ""
    if not strategies and expanded:
        strategy = _MULTI
    elif _MULTI in strategies or _EQUITY_MULTI in strategies:
        multi = _MULTI if _MULTI in strategies else _EQUITY_MULTI
        if expanded and strategy in strategies:
            legacy = f" · {strategy}"
        strategy = f"{strategy} + {multi}" if strategy in strategies else multi
    card = discord.Embed(
        title=f"{strategy} · 收盘",
        description=(
            f"期权上涨比例 **{rate}** · 已计 {count} 笔\n"
            f"上涨 {up} 笔 · 下跌 {down} 笔 · 持平 {flat} 笔\n"
            f"{day:%Y-%m-%d} ET · 首次卖一 → 离场买一"
        ),
        colour=0x70D5B6,
    )
    details = (
        f"未投递入场 {missed} 笔 · 未定价 {missing} 笔 · 报价筛除 {state.get('skipped', 0)} 次\n"
        f"已检查 {state.get('observed', '—')}/{state.get('expected', '—')} 分钟"
        f" · 行情不完整 {state.get('incomplete', 0)} 分钟"
    )
    if state.get("errors"):
        details += f"\n策略计算异常 {state['errors']} 分钟"
    if state.get("skip_reasons"):
        details += "\n" + " · ".join(
            f"{name} {number}" for name, number in sorted(state["skip_reasons"].items())
        )
    card.add_field(name="行情与筛选", value=details, inline=False)
    if outcomes:
        card.add_field(
            name=f"ETF 方向观察 · {outcomes.total()} 次 · 不计入期权统计",
            value=(
                f"触及目标 {outcomes['TP']} 次 · 失效 {outcomes['SL']} 次\n"
                f"到时或收盘 {outcomes['TIME'] + outcomes['CLOSE']} 次"
                f" · 数据中断 {outcomes['GAP']} 次"
            ),
            inline=False,
        )
    card.set_footer(text="AXIS · 期权参考价涨跌不代表实际成交或收益")
    _daily_rows(card, {labels.get(group, group + legacy): rows for group, rows in by_asset.items()})
    return card


def daily_card(day: date, state: dict) -> discord.Embed:
    return _quote_daily_card(day, state, "开盘首破", include_proxy=True)


def trend_daily_card(day: date, state: dict, *, watch: dict | None = None) -> discord.Embed:
    return _quote_daily_card(day, state, _MOMENTUM, watch=watch)


def _guild_sender(channel: discord.TextChannel) -> discord.Member:
    if not isinstance(channel, discord.TextChannel) or channel.guild.me is None:
        raise PermissionError("FLOW requires a guild text channel")
    return channel.guild.me


def _same_lotto(old: discord.Embed, new: discord.Embed) -> bool:
    # Watch/skip and confirmation/close each share a stable stamp, never each other.
    prefix = "SPY LOTTO · 0DTE · "
    stamp = (new.description or "").split("\n")[-1]
    return (
        (new.title or "").startswith(prefix)
        and (old.title or "").startswith(prefix)
        and stamp.startswith(("尾盘观察 · `", "突破确认 · `"))
        and (old.description or "").split("\n")[-1] == stamp
    )


async def find_delivery(
    channel: discord.TextChannel, card: discord.Embed
) -> discord.Message | None:
    """Recover an acknowledged send after a lost database commit, without posting again."""
    sender = _guild_sender(channel)
    async for old in channel.history(limit=40):
        if old.author.id == sender.id and old.embeds and _same_lotto(old.embeds[0], card):
            return old
        if (
            old.author.id == sender.id
            and old.embeds
            and card.image.url == "attachment://opening.png"
            and old.embeds[0].title == card.title
            and (day := (card.description or "").partition("`")[2][:10])
            and f"`{day} " in (old.embeds[0].description or "")
            and "历史回放" not in (old.embeds[0].description or "")
            and "历史回放" not in (card.description or "")
        ):
            return old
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
    channel: discord.TextChannel,
    card: discord.Embed,
    *,
    image: bytes | None = None,
    existing: int | None = None,
    silent: bool = False,
) -> discord.Message:
    """Edit dashboards in place. Reconcile a lost receipt before creating a new message."""
    is_board = card.image.url == "attachment://opening.png"
    filename = "opening.png" if is_board else "axis.png"
    if image:
        card.set_image(url=f"attachment://{filename}")
    if existing:
        _guild_sender(channel)
        msg = channel.get_partial_message(existing)
        if image:
            return await msg.edit(
                embed=card,
                attachments=[discord.File(BytesIO(image), filename)],
                allowed_mentions=discord.AllowedMentions.none(),
            )
        return await msg.edit(embed=card)
    if matched := await find_delivery(channel, card):
        if _same_lotto(matched.embeds[0], card) and matched.embeds[0].title != card.title:
            return await deliver(channel, card, existing=matched.id)
        if is_board and image:
            return await deliver(channel, card, image=image, existing=matched.id)
        return matched
    options = {"silent": True} if silent else {}
    if image:
        return await channel.send(
            embed=card,
            file=discord.File(BytesIO(image), filename),
            allowed_mentions=discord.AllowedMentions.none(),
            **options,
        )
    return await channel.send(
        embed=card, allowed_mentions=discord.AllowedMentions.none(), **options
    )
