"""One-off internal FLOW research report. Rendering never publishes a message."""

from typing import Any

import discord

from app.services.flow_strategy import FEE_PER_SIDE, LABELS, NOTIONAL, SLIPPAGE_BPS, STRATEGIES


def _usd(value: float | None) -> str:
    if value is None:
        return "—"
    sign = "-" if value < 0 else "+" if value > 0 else ""
    return f"{sign}${abs(value):,.2f}"


def _summary(row: dict[str, Any]) -> str:
    if not row["trades"]:
        return "无完整交易"
    return f"{row['trades']} 笔 · {row['win_rate']:.2f}% · {_usd(row['net'])}"


def backtest_card(report: dict[str, Any]) -> discord.Embed:
    """Render the output of scripts/flow_backtest.py as one compact Discord embed."""
    winner = report["winner"]
    label = LABELS[winner] if winner else "训练期无可选策略"
    symbols = " · ".join(sorted(report["complete_by_symbol"]))
    card = discord.Embed(
        title="AXIS · 日内策略回测",
        description=(
            f"{report['start']} — {report['end']} · {report['sessions']} 个交易日\n"
            f"{symbols}\n"
            f"**{label}** · 仅供内部模拟验证\n"
            f"用前 70% 交易日的风险调整表现选策略，{report['split']} 起独立检验。"
        ),
        colour=0x66DFB6,
    )
    strategies = report["strategies"]
    card.add_field(
        name="股票与 ETF · 样本外笔数 / 胜率 / 净盈亏",
        value="\n".join(
            f"{LABELS[key]}　{_summary(strategies[key]['test'])}" for key in STRATEGIES
        ),
        inline=False,
    )
    if winner:
        chosen = strategies[winner]
        test = chosen["test"]
        lines = [
            f"训练期　{_summary(chosen['train'])}",
            f"样本外　**{_summary(test)}**",
            f"全样本　{_summary(chosen['all'])}",
        ]
        if test["trades"]:
            pf = test["profit_factor"]
            ratio = f"{pf:.3f}" if pf is not None else "—"
            lines.append(f"样本外盈亏因子 {ratio} · 已平仓最大回撤 ${test['max_drawdown']:,.2f}")
            if report.get("stress_net") is not None:
                lines.append(f"同批交易单边滑点改为 2 基点，净额 {_usd(report['stress_net'])}")
                if test["net"] > 0 and report["stress_net"] < 0:
                    lines.append("⚠️ 滑点加倍后由盈转亏，尚未验证稳定优势。")
        card.add_field(name=f"{label} · 标的模拟", value="\n".join(lines), inline=False)
    card.add_field(
        name="标的成交假设",
        value=(
            f"下一分钟开盘入场，每笔上限 ${NOTIONAL:,}，各标的可同时持仓。"
            f"单边费用 ${FEE_PER_SIDE:g}，滑点 {SLIPPAGE_BPS:g} 基点。"
            "同一分钟触及止盈和止损时按止损计。"
        ),
        inline=False,
    )
    options = report.get("options")
    if options:
        n, total, wins = options["trades"], options["candidates"], options["wins"]
        lines = [f"可配对成交 {n}/{total} 笔 · 缺失成交记录 {total - n} 笔"]
        if n:
            lines += [
                f"扣费后 {wins} 胜 · 胜率 {100 * wins / n:.2f}% · **净额 {_usd(options['net'])}**",
                f"毛额 {_usd(options['gross'])} · 单边滑点 2% 时净额 {_usd(options['stress'])}",
                "每笔 1 张，入场和离场各取决策后下一分钟首笔成交，单边费用 $1、滑点 1%。",
            ]
        else:
            lines.append("无完整成交对，无法计算胜率或盈亏。")
        lines.append("缺失样本已排除，可能产生选择偏差。历史成交价无法保证实际成交。")
        card.add_field(
            name=f"入选策略 · 期权独立回放　{options['start']} — {options['end']}",
            value="\n".join(lines),
            inline=False,
        )
    card.set_footer(text="AXIS · 管理员测试 · 美元 · 历史模拟，非实盘战绩，不计入会员统计")
    return card
