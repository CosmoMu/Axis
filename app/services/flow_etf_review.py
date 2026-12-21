"""Session-local review with separate ETF and stock ledgers for each strategy."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from decimal import Decimal

from app.services.flow import EQUITY_RULE, ETF_RULE, LIVE_ETFS
from app.services.flow_portfolio import _drawdown, commission_breakdown, money
from app.services.flow_universe import valid_root


def _price(value) -> bool:
    return type(value) in (int, float) and 0 < value < float("inf")


def _settlement(trade: dict) -> tuple[datetime, dict] | None:
    """Never substitute a single contract, skip a missing leg or treat an open plan as flat."""
    try:
        at = datetime.fromisoformat(trade["exit_at"])
        plan = trade["plan"]
        if at.tzinfo is None or not isinstance(plan["events"], list):
            return None
        if any(type(plan[k]) is not int or plan[k] < 0 for k in ("qty", "remaining", "exit_qty")):
            return None
        held = plan["qty"]
        if not held:
            return None
        for event in plan["events"]:
            action, qty = event["action"], event["qty"]
            if action not in ("ADD", "TP1", "TP2") or type(qty) is not int or qty < 0:
                return None
            if qty and not _price(event["price"]):
                return None
            held += qty if action == "ADD" else -qty
            if held <= 0:
                return None
        if held != plan["remaining"] + plan["exit_qty"]:
            return None
        return at, commission_breakdown(trade)
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return None


def _summary(trades: list[dict]) -> dict:
    returns = []
    changes = defaultdict(Decimal)
    fees = []
    wins = 0
    for trade in trades:
        if trade.get("unpriced") or not all(_price(trade.get(k)) for k in ("entry", "exit")):
            continue
        returns.append(Decimal(str(trade["exit"])) / Decimal(str(trade["entry"])) - 1)
        if result := _settlement(trade):
            at, costs = result
            changes[at] += Decimal(str(costs["net"]))
            fees.append(Decimal(str(costs["fees"])))
            wins += Decimal(str(costs["net"])) > 0

    # Group simultaneous exits before measuring drawdown. No account balance is assumed.
    n = len(returns)
    all_settled = bool(trades) and len(fees) == len(trades)
    drawdown, _, net = _drawdown(changes, 0) if all_settled else (None, None, None)
    return {
        "samples": len(trades),
        "priced": n,
        "missing_quotes": len(trades) - n,
        "mean_change_pct": money(100 * sum(returns) / n) if n else None,
        "up_pct": money(100 * sum(r > 0 for r in returns) / n) if n else None,
        "settled": len(fees),
        "net_wins": wins,
        "net_win_pct": money(Decimal(100 * wins) / len(fees)) if fees else None,
        "fees_usd": money(sum(fees)) if all_settled else None,
        "net_usd": net,
        "max_drawdown_usd": drawdown,
        "changes_usd": [
            {"exit_at": at.isoformat(), "net_usd": money(changes[at])} for at in sorted(changes)
        ],
    }


def etf_review(state: dict) -> dict:
    """Count delivered 5/3/1 entries by original ledger index, never by symbol alone."""
    trend = state.get("trend") or {}
    receipts = trend.get("receipts") or {}
    groups = {ETF_RULE: [], "first_shadow": [], "trend_shadow": []}
    stocks = {EQUITY_RULE: [], "first_shadow": [], "trend_shadow": []}
    for book, control in ((state, "first_shadow"), (trend, "trend_shadow")):
        for i, trade in enumerate(book.get("trades") or []):
            if (
                not isinstance(trade, dict)
                or not isinstance(trade.get("symbol"), str)
                or not valid_root(trade["symbol"])
                or trade.get("missed_entry")
                or trade.get("proxy")
            ):
                continue
            is_etf = trade["symbol"] in LIVE_ETFS
            target = groups if is_etf else stocks
            rule = ETF_RULE if is_etf else EQUITY_RULE
            if trade.get("etf_shadow"):
                target[control].append(trade)
            elif (
                book is trend
                and trade.get("entry_rule") == rule
                and not trade.get("opening_shadow")
                and type(receipts.get(f"entry{i}")) is int
                and receipts[f"entry{i}"] > 0
            ):
                target[rule].append(trade)
    return {
        "groups": {key: _summary(trades) for key, trades in groups.items()},
        "equities": {key: _summary(trades) for key, trades in stocks.items()},
        "basis": (
            "首笔卖一至退出买一的等权变化及上涨比例仅计有效报价。"
            "按计划张数、加仓和分批止盈估算佣金及 SEC 费用，按最终退出时间合并同刻净额。"
            "扣费后胜率仅统计可结算的计划，净额为正计胜。"
            "累计净额和最大回撤仅在全组可结算时计算，单位美元，不含持仓中浮动盈亏。"
            "仅作报价对照，非账户成交，不自动切换策略。"
        ),
        "auto_switch": False,
    }
