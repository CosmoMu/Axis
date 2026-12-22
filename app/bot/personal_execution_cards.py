"""个人交易频道的中文展示层。原始错误及券商标识不直接回显。"""

from __future__ import annotations

from datetime import UTC
from decimal import Decimal

import discord

from app.bot.moomoo_activity_cards import _instrument
from app.domain.personal_execution import FlowSizeMode
from app.services.personal_execution import OrderView, PersonalExecutionStatus, PositionView
from app.services.trading_calendar import ET

AXIS_GREEN = 0x86F7A8
QUIET_BLACK = 0x111411
PANEL_TITLE = "💹 AXIS · 个人交易控制"
LEGACY_TITLE = "💹 AXIS · PERSONAL MOOMOO EXECUTION"

SIZE_OPTIONS = {
    FlowSizeMode.USD_200: ("200 美元", "首笔目标 $200，最多 $300 · 加仓最多 $200"),
    FlowSizeMode.USD_500: ("500 美元", "首笔最多 $500 · 加仓最多 $500"),
    FlowSizeMode.PCT_5: ("账户净值的 5%", "首笔最多 5% · 加仓最多 5%"),
    FlowSizeMode.PCT_10: ("账户净值的 10%", "首笔最多 10% · 加仓最多 10%"),
    FlowSizeMode.PCT_20: ("账户净值的 20%", "首笔最多 20% · 加仓最多 20%"),
}

_ACTIONS = {
    "BUY": "买入",
    "SELL": "卖出",
    "ENTRY": "开仓",
    "ADD": "加仓",
    "TP1": "第一次止盈",
    "TP2": "第二次止盈",
    "TP50": "止盈 50%",
    "TP100": "止盈 100%",
    "EXIT": "离场",
    "STOP_EXIT": "止损离场",
    "TRAILING_EXIT": "移动止损离场",
    "SWING_CLOSE_EXIT": "波段清仓",
}
_STATES = {
    "DRY_RUN_VALIDATED": "校验通过，未下单",
    "PENDING": "提交状态待核对",
    "SUBMITTED": "已提交，等待成交确认",
    "PARTIALLY_FILLED": "部分成交",
    "FILLED": "全部成交",
    "CANCELLED": "已撤销",
    "REJECTED": "已拒绝",
    "EXPIRED": "已过期",
    "FAILED": "处理失败",
    "ACTIVE": "持有中",
    "PAUSED": "已暂停",
    "CLOSED": "已平仓",
    "CLOSED_MANUAL": "手动平仓",
    "INITIAL": "初始保护",
    "RUNNER": "保留尾仓",
    "TRAILING": "移动保护",
    "BREAKEVEN": "保本保护",
    "PENDING_ENTRY": "等待入场",
    "BREAKEVEN_PROTECTED": "已设保本保护",
    "SYNC_ERROR": "对账异常",
    "ENTRY_EXPIRED": "入场已过期",
    "CANCELLED_ENTRY": "已取消入场",
    "BROKER_REJECTED": "券商已拒绝",
    "MANUAL_MOOMOO": "手动持仓",
    "AXIS_AUTO": "策略持仓",
    "AXIS_AUTO_MANUAL_ADD": "手动加仓",
    "券商持仓": "券商持仓",
    "只读": "只读",
    "不代表策略已接管": "不代表策略已接管",
}
_CONTROLS = {
    "pause_new_entries": "暂停开仓",
    "pause_auto_management": "暂停管理",
    "auto_follow_enabled": "自动跟随",
    "auto_risk_management_enabled": "自动风控",
    "manual_position_sync_enabled": "同步手动仓",
}
_EVENTS = {
    "FLOW_DRY_RUN": "只读校验通过",
    "FLOW_LIVE_STARTED": "实盘自动交易已启用",
    "FLOW_DAILY_STOPPED": "连续两笔亏损 · 今天停止开仓与加仓",
    "FLOW_CHECK_REQUIRED": "交易检查提醒",
    "CONTROL_TOGGLE_CHANGED": "交易设置已更新",
    "FLOW_SIZE_CHANGED": "个人仓位已更新",
    "FLOW_FUNDS_FAILED": "资金检查未通过",
    "FOLLOW_SCOPE_CHANGED": "跟随范围已更新",
    "BROKER_POSITION_IGNORED": "已跳过不支持的持仓",
    "BROKER_POSITION_IMPORTED": "已同步持仓",
    "BROKER_POSITION_CLOSED": "已清仓",
    "BROKER_POSITION_ADDED": "已加仓",
    "BROKER_POSITION_PARTIALLY_CLOSED": "已减仓",
    "AUTO_ENTRY_SKIPPED": "已跳过开仓",
    "SWING_CLOSE_ORDER_CREATED": "已建立波段清仓计划",
    "DRY_RUN_ENTRY_VALIDATED": "开仓校验通过，未下单",
    "ENTRY_PENDING_BROKER_ACK": "开仓等待券商回执",
}
_REASONS = {
    "FLOW_DAILY_LOSS_LIMIT": "已连续两笔净亏，今天不再开仓或加仓。保留原有离场风控。",
    "FLOW_DAILY_LOSS_UNVERIFIED": "成交明细尚未核对完整。暂停开仓和加仓，请核对券商记录。",
    "FLOW_BROKER_LOCKED": "交易已锁定。请在本机 OpenD 解锁并核对持仓，系统不会补单。",
    "FLOW_ACK_MISSING": "未收到唯一的委托回执。请在券商核对，不会自动重发。",
    "FLOW_ACK_AMBIGUOUS": "回执存在冲突，无法确认委托归属。请立即到券商核对。",
    "FLOW_BEFORE_START": "信号早于实盘启动时间，已跳过。",
    "FLOW_START_REQUIRED": "请先核对金额，在最新面板点击「启动实盘」。",
    "FLOW_PREFLIGHT_FAILED": "提交前检查未完成，未发送委托。请核对持仓。",
    "FLOW_STALE_PANEL": "面板已更新，请使用频道底部的最新面板。",
    "FLOW_CONTROLS_CHANGED": "控制项已变更，保留当前设置。请逐项核对开关。",
    "FLOW_ACCOUNT_NOT_FLAT": "账户已有持仓，跳过新开仓。",
    "FLOW_CONTRACT_OCCUPIED": "该合约已有持仓，避免与手动交易混合，已跳过。",
    "FLOW_STRATEGY_POSITION_OPEN": "已有未平或待核对的策略仓，跳过新开仓。",
    "FLOW_CASH_CHECK_UNAVAILABLE": "无法核实该合约的现金可买张数，已跳过。",
    "FLOW_OPEN_ORDER": "还有未完成的委托，已跳过本次操作。",
    "FLOW_PENDING_ORDER": "前一笔委托尚未核实，请先核对券商记录。",
    "FLOW_PAUSED": "交易面板已暂停相关操作。",
    "FLOW_EXIT_UNFILLED": "卖出委托未全部成交，请立即核对剩余持仓。",
    "FLOW_RECONCILIATION_REQUIRED": "委托状态不明，请在券商核对。系统不会重复下单。",
    "BUDGET_BELOW_ONE_CONTRACT": "可用预算不足一张。",
    "FLOW_SIZE_UNAVAILABLE": "未能核对首笔仓位设置，已跳过加仓。",
    "FLOW_SIZE_CHANGED_DURING_ENTRY": "仓位设置发生变化，已跳过本次开仓。",
    "ACCOUNT_BUDGET_UNAVAILABLE": "无法核实美元余额或购买力。",
    "MAX_CHASE_EXCEEDED": "最新卖价已超出允许的追价范围。",
    "FLOW_NOT_ARMED": "自动跟随或风险管理的启用条件尚未满足。",
    "FLOW_NOT_RECONCILED": "首次账户对账尚未完成。",
    "FLOW_NOT_IN_SESSION": "当前不在交易时段。",
    "FLOW_ENTRY_EXPIRED": "已错过入场时间。",
    "FLOW_EVENT_STALE": "操作信号已过期。",
    "FLOW_UNPRICED_EXIT": "离场时缺少有效报价，请立即核对持仓。",
    "FLOW_QUOTE_UNSAFE": "报价无效或买卖价差过大。",
    "FLOW_STALE_SNAPSHOT": "报价或账户数据已过期。",
    "FLOW_ADD_UNSAFE": "不满足加仓条件。",
    "FLOW_LIQUIDITY": "成交量或未平仓量不足。",
    "FLOW_EXTERNAL_ACTIVITY": "发现其他交易，无法确认剩余持仓归属。",
    "FLOW_POSITION_MISMATCH": "持仓或可卖数量与成交记录不符。",
    "FLOW_ORDER_UNVERIFIED": "券商委托尚未核实。",
    "FLOW_POSITION_UNAVAILABLE": "没有可核实的对应持仓。",
    "FLOW_FILL_MISMATCH": "成交数量、方向或均价不一致。",
    "FLOW_FILL_SEQUENCE": "成交先后顺序无法核实。",
    "FLOW_NO_OWNED_POSITION": "没有已确认的策略持仓。",
    "FLOW_AMBIGUOUS_FILLS": "成交记录存在重复或缺失。",
    "FLOW_INELIGIBLE": "信号不满足当前策略条件。",
    "FLOW_INVALID_TICK": "报价不符合允许的价格精度。",
    "MOOMOO_QUOTE_UNAVAILABLE": "暂时无法读取合约报价。",
    "MOOMOO_ACCOUNT_READ_FAILED": "暂时无法读取账户，请检查网关。",
}


def _money(value: Decimal | None) -> str:
    if value is None:
        return "—"
    return (
        f"${value:,.4f}".rstrip("0").rstrip(".")
        if value != value.quantize(Decimal(".01"))
        else f"${value:,.2f}"
    )


def _action(value: object) -> str:
    return _ACTIONS.get(str(value).removeprefix("FLOW_"), "交易操作")


def _contract(code: object) -> str:
    label, option = _instrument(str(code))
    if option:
        return label[:-1] + (" 看涨" if label.endswith("C") else " 看跌")
    return label


def _scope(name: object) -> str:
    return "全部合规信号" if name == "ALL_ELIGIBLE_SIGNALS" else "仅本人信号"


def _when(value) -> str:
    when = value if value.tzinfo else value.replace(tzinfo=UTC)
    return when.astimezone(ET).strftime("%m/%d %H:%M:%S 美东")


def event_name(event_type: str) -> str:
    if event_type.endswith("_TRIGGERED"):
        return _action(event_type.removesuffix("_TRIGGERED")) + "已触发"
    return _EVENTS.get(event_type, "交易状态更新")


def awaiting_live_start(status: PersonalExecutionStatus) -> bool:
    return (
        status.flow_only
        and status.execution_mode == "LIVE"
        and status.broker_environment == "REAL"
        and status.flow_live_started_at is None
        and not status.auto_follow_enabled
        and not status.auto_risk_management_enabled
        and status.pause_new_entries
        and status.pause_auto_management
        and not status.manual_position_sync_enabled
    )


def control_error(reason: str) -> str:
    return _REASONS.get(reason, "请检查账户连接与交易权限，并刷新对账。")


def personal_control_embed(status: PersonalExecutionStatus) -> discord.Embed:
    dry = status.execution_mode == "DRY_RUN"
    only = status.flow_only
    env = "真实账户" if status.broker_environment == "REAL" else "模拟账户"
    if dry:
        state = "只读验收 · 不会下单"
    elif status.daily_block:
        state = (
            "实盘 · 今日停止开仓和加仓"
            if status.daily_block == "FLOW_DAILY_LOSS_LIMIT"
            else "实盘 · 等待核对成交"
        )
    elif awaiting_live_start(status):
        state = "实盘模式 · 待本人启动"
    elif only and status.flow_live_started_at is None:
        state = "实盘未启动 · 请检查控制项"
    elif not status.connected:
        state = "实盘模式 · 等待对账，请核对券商持仓"
    elif status.pause_auto_management or not status.auto_risk_management_enabled:
        state = "实盘模式 · 自动交易与风控暂停"
    elif status.pause_new_entries or not status.auto_follow_enabled:
        state = "实盘模式 · 暂停开仓和加仓，风控开启"
    else:
        state = "实盘自动交易已启用 · 仅限价委托"
    embed = discord.Embed(
        title=PANEL_TITLE,
        description=f"**{state}**"
        + (
            "\n仅限本人 · 1 分钟放量预警入场 · 手动仓不接管"
            if only
            else "\n仅限本人 · " + _scope(status.follow_scope)
        ),
        color=AXIS_GREEN if status.connected else 0xD66A6A,
    )
    embed.add_field(name="连接", value="已连接" if status.connected else "等待对账")
    embed.add_field(name="账户", value=env)
    embed.add_field(name="总资产 · 美元", value=_money(status.account_equity))
    embed.add_field(name="自动跟随", value="开启" if status.auto_follow_enabled else "关闭")
    embed.add_field(
        name="自动风控", value="开启" if status.auto_risk_management_enabled else "关闭"
    )
    embed.add_field(name="策略待处理委托", value=str(status.active_orders))
    embed.add_field(
        name="暂停开仓 · 含加仓",
        value="是" if status.pause_new_entries or status.daily_block else "否",
    )
    embed.add_field(
        name="暂停管理 · 含止盈止损", value="是" if status.pause_auto_management else "否"
    )
    embed.add_field(
        name="最近对账",
        value=_when(status.last_reconciled_at) if status.last_reconciled_at else "等待首次对账",
    )
    if only:
        if not dry:
            embed.add_field(
                name=f"今日连亏 · {status.daily_losses} / 2",
                value=control_error(status.daily_block)
                if status.daily_block
                else "按美东平仓日统计，扣估算费用。连亏两笔当天停止开仓和加仓。",
                inline=False,
            )
        if not dry and status.flow_live_started_at:
            embed.add_field(name="本人启动时间", value=_when(status.flow_live_started_at))
        if awaiting_live_start(status) and not status.daily_block:
            embed.add_field(
                name="下一步 · 启动实盘",
                value="请先核对下方仓位。点击后同时开启跟随和风控，解除两项暂停。"
                "后续合格信号将使用真实资金自动下单，不补旧单。",
                inline=False,
            )
        elif status.pause_auto_management:
            embed.add_field(
                name="全部自动操作已暂停",
                value="不再开仓、加仓、止盈或止损。请自行核对持仓及未完成委托。",
                inline=False,
            )
        size = FlowSizeMode(status.flow_size_mode)
        label, detail = SIZE_OPTIONS[size]
        if (
            size in {FlowSizeMode.PCT_5, FlowSizeMode.PCT_10, FlowSizeMode.PCT_20}
            and status.account_equity
        ):
            allowance = size.allowance(max(Decimal(0), status.account_equity))
            detail += f"\n按当前净值，每次最多 {_money(allowance)}"
        embed.add_field(
            name=f"当前仓位设置 · {label}",
            value=f"{detail}\n只加一次，最多为首笔成交张数的一半，向上取整。"
            "\n持续生效，直到再次修改。已有仓位沿用原设置。",
            inline=False,
        )
    else:
        embed.add_field(name="购买力 · 美元", value=_money(status.buying_power))
        embed.add_field(
            name="同步手动仓", value="开启" if status.manual_position_sync_enabled else "关闭"
        )
        embed.add_field(name="已同步持仓", value=str(status.active_positions))
    embed.set_footer(
        text="面板开关无法解除只读模式 · 实际成交见真实账户记录"
        if dry
        else "请以券商成交记录为准 · 暂停不会自动清仓"
    )
    return embed


def help_embed() -> discord.Embed:
    card = discord.Embed(
        title="📖 AXIS · 交易控制使用说明",
        color=AXIS_GREEN,
        description="**先看顶部状态。** 显示「只读验收」时，即使开启跟随也不会下单。"
        "显示「待本人启动」时，请核对仓位再点「启动实盘」。此后新信号可自动使用真实资金。",
    )
    for name, text in [
        (
            "① 先核对账户",
            "点「刷新对账」核对时间，点「持仓」查看券商持仓。手动仓由你管理。",
        ),
        (
            "② 区分委托和成交",
            "符合条件时先提交限价委托，再发策略参考卡。已提交仍可能未成交。"
            "仅「真实账户记录」显示逐笔成交汇总的均价。",
        ),
        (
            "③ 两个自动开关",
            "跟随控制开仓和加仓，风控管理离场。实盘开仓需两项开启且均未暂停。",
        ),
        (
            "④ 暂停与恢复",
            "「开仓开关」只暂停开仓和加仓。「管理开关」还会暂停止盈、止损和离场。再点一次恢复。",
        ),
        (
            "⑤ 异常时先保护持仓",
            "暂停不会撤销已提交的委托或清仓。断线或卖出未成交时请立即到券商核对。",
        ),
        (
            "⑥ 仓位下拉菜单",
            "选一次持续生效，重启后保留。默认首笔目标 200 美元，最多 300 美元。比例档按净值计算。"
            "只加一次，最多加首笔成交张数的一半，向上取整，仍受加仓金额限制。",
        ),
        (
            "⑦ 手动仓与资金不足",
            "其他手动仓不妨碍开仓。已有相同合约或未平策略仓则跳过。"
            "资金不足时整笔跳过，详情见「真实账户记录」。",
        ),
        (
            "⑧ 连续两笔亏损",
            "只统计本策略实际平仓，按整笔扣估算费用后计算。连亏两笔当天不再买入，"
            "仍可止盈止损。手动仓、只读计划和未成交委托不计入，重启不能解除当日限制。",
        ),
    ]:
        card.add_field(name=name, value=text, inline=False)
    card.set_footer(text="只读模式不能从这里切换为实盘 · 仅本人可见")
    return card


def positions_embed(rows: tuple[PositionView, ...]) -> discord.Embed:
    embed = discord.Embed(title="当前持仓", color=QUIET_BLACK)
    if not rows:
        embed.description = "暂无可显示的持仓。"
    for item in rows[:12]:
        pnl = "—" if item.return_pct is None else f"{item.return_pct:+.2f}%"
        unit = "张" if _instrument(item.contract_code)[1] else "股"
        tags = " · ".join(
            _STATES.get(v, "待核对") for v in (item.status, item.risk_stage, item.source)
        )
        embed.add_field(
            name=f"{_contract(item.contract_code)} · {item.quantity} {unit}",
            value=(
                f"成本 {_money(item.average_cost)} · "
                f"现价 {_money(item.current_price)} · {pnl}\n{tags}"
            ),
            inline=False,
        )
    if len(rows) > 12:
        embed.set_footer(text="仅显示前 12 项，完整持仓请在券商查看。")
    return embed


def orders_embed(rows: tuple[OrderView, ...]) -> discord.Embed:
    embed = discord.Embed(title="策略委托与只读校验", color=QUIET_BLACK)
    if not rows:
        embed.description = "暂无策略委托或通过校验的计划。"
    for item in rows[:12]:
        actual = (
            f"成交 {item.filled} 张 · 均价见「真实账户记录」" if item.filled else "暂无已确认成交"
        )
        embed.add_field(
            name=f"{_action(item.side)} · {_contract(item.contract_code)}",
            value=(
                f"{_action(item.purpose)} · {item.quantity} 张 · 限价 {_money(item.limit_price)}\n"
                f"{actual}\n{_STATES.get(item.status, '待核对')} · {_when(item.created_at)}"
            ),
            inline=False,
        )
    embed.set_footer(text="仅显示最近 12 笔策略记录，手动委托请在券商查看。")
    return embed


def event_embed(event_type: str, payload: dict[str, object]) -> discord.Embed:
    if event_type == "FLOW_FUNDS_FAILED":
        dry = payload.get("mode") != "LIVE"
        headline = f"{_contract(payload.get('contract'))} · {_action(payload.get('action'))}"
        rejected = payload.get("reason") == "FLOW_BROKER_FUNDS_REJECTED"
        explanation = (
            "券商提示资金不足，已拒绝委托。"
            if rejected
            else "资金不足或现金可买张数不足，已跳过本次操作。"
        )
        return discord.Embed(
            title="只读验收 · 操作失败" if dry else "AXIS · 操作失败",
            description=f"**{headline}**\n{explanation}\n"
            + ("只读检查，未下单。" if dry else "不会自动重试，请核对券商记录。"),
            color=0xD66A6A,
        )
    if event_type in {"FLOW_CHECK_REQUIRED", "FLOW_DRY_RUN"}:
        dry = event_type == "FLOW_DRY_RUN" or payload.get("mode") == "DRY_RUN"
        title = "5/3/1 · 只读验收" if dry else "5/3/1 · 请核对券商委托"
        reason = payload.get("reason")
        text = (
            _REASONS.get(str(reason), "未能核实交易条件，请检查网关、委托和持仓。")
            if reason
            else f"通过 · {payload.get('quantity')} 张 · 限价 ${payload.get('limit')}"
        )
        headline = f"{_contract(payload.get('contract'))} · {_action(payload.get('action'))}"
        return discord.Embed(
            title=title,
            description=f"{headline}\n{text}" + ("\n未下单" if dry else ""),
            color=AXIS_GREEN if not reason else 0xE9B870,
        )
    embed = discord.Embed(title=f"AXIS · {event_name(event_type)}", color=AXIS_GREEN)
    if event_type == "FLOW_DAILY_STOPPED":
        embed.description = (
            f"{payload.get('day')} 美东 · 仅统计策略实盘平仓，已扣估算费用。"
            "\n今天不再开仓或加仓，离场风控不受此限制。下个交易日重新计数。"
        )
    elif event_type == "FLOW_LIVE_STARTED":
        label, _ = SIZE_OPTIONS.get(str(payload.get("size")), ("请核对面板", ""))
        embed.description = (
            f"仓位 · {label}\n自动跟随和风控已开启。仅处理启动后的新信号，手动仓由你管理。"
        )
    elif event_type == "CONTROL_TOGGLE_CHANGED":
        label = _CONTROLS.get(str(payload.get("control")), "交易设置")
        embed.description = f"{label} · {'开启' if payload.get('enabled') else '关闭'}"
    elif event_type == "FLOW_SIZE_CHANGED":
        label, detail = SIZE_OPTIONS.get(str(payload.get("size")), ("请刷新面板", ""))
        embed.description = (
            f"当前仓位设置 · {label}\n{detail}\n持续生效，直到再次修改。已有仓位不变。"
        )
    elif event_type == "FOLLOW_SCOPE_CHANGED":
        embed.description = _scope(payload.get("follow_scope"))
    else:
        fields = {
            "contract": "合约",
            "quantity": "数量",
            "limit_price": "限价",
            "budget": "预算",
            "reason": "原因",
        }
        for key, name in fields.items():
            value = payload.get(key)
            if value is None:
                continue
            if key == "contract":
                value = _contract(value)
            if key == "reason":
                value = _REASONS.get(str(value), "请刷新对账并核对券商记录。")
            embed.add_field(name=name, value=str(value)[:256], inline=False)
    return embed
