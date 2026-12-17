"""只读比较 AXIS 已投递期权信号的正式方案与后台对照。"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from sqlalchemy import select, text

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.config import Settings  # noqa: E402
from app.db.models import FlowSession  # noqa: E402
from app.db.session import Database  # noqa: E402
from app.integrations.flow_quotes import commission  # noqa: E402
from app.services.flow import DYNAMIC_HOLD, comparison_legs  # noqa: E402
from app.services.trading_calendar import ET  # noqa: E402

GUILD_ID = 1543309921066684567
NEW_CONTROLS = {"risk30", "confirm20"}
LABELS = {
    "risk20": "受限加仓＋提前移动 20%",
    "risk30": "受限加仓＋提前移动 30%",
    "confirm20": "受限加仓＋提前移动＋两根确认 20%",
    "base20": "原版 20%",
    "base25": "初始 25%",
    "base30": "初始 30%",
    "score30": "触及 -30% 重新评分",
    "trend20": "两根确认",
    "trail20": "浮盈 10% 起移动",
    "combo20": "趋势＋提前移动",
    "no_add": "不加仓",
}


async def read_sessions(db: Database, start: date, end: date) -> list[tuple[date, dict]]:
    query = (
        select(FlowSession.session_date, FlowSession.payload)
        .where(FlowSession.guild_id == GUILD_ID, FlowSession.session_date.between(start, end))
        .order_by(FlowSession.session_date)
    )
    async with db.session() as session:
        if session.get_bind().dialect.name == "postgresql":
            await session.execute(text("SET TRANSACTION READ ONLY"))
        return [(day, state) for day, state in await session.execute(query)]


@dataclass(frozen=True)
class Score:
    gross: Decimal
    stressed: Decimal
    fees: Decimal

    @property
    def net(self) -> Decimal:
        return self.gross - self.fees


def _price(value) -> Decimal:
    if type(value) not in (float, int) or not 0 < value < float("inf"):
        raise ValueError("无有效报价")
    return Decimal(str(value))


def _stamp(day: date, value: str) -> datetime:
    ts = datetime.fromisoformat(value)
    if ts.tzinfo is None or ts.astimezone(ET).date() != day:
        raise ValueError("时间不在当前交易日")
    return ts


def _score(day: date, primary: dict, leg: dict, finished: bool) -> Score | str:
    """Use the entry ask, actual ADD/TP quote observations and final bid once each."""
    if not isinstance(leg, dict) or leg.get("unpriced"):
        return "missing"
    try:
        plan = leg["plan"]
        entry = _price(primary["entry"])
        last = _stamp(day, primary["entry_at"])
        bought = left = plan["qty"]
        if type(left) is not int or left <= 0 or _price(plan["initial_ask"]) != entry:
            return "missing"
        if not leg.get("exit_at"):
            return "missing" if finished or "exit" in leg else "open"
        end = _stamp(day, leg["exit_at"])
        cost = entry * bought * 100
        fees = commission(bought)
        proceeds = Decimal(0)
        for event in plan["events"]:
            ts = _stamp(day, event["at"])
            qty, price = event["qty"], _price(event["price"])
            if ts <= last or type(qty) is not int or qty < 0:
                return "missing"
            last = ts
            if event["action"] == "ADD" and qty:
                cost += qty * price * 100
                left += qty
                bought += qty
            elif event["action"] in ("TP1", "TP2") and qty < left:
                proceeds += qty * price * 100
                left -= qty
            else:
                return "missing"
            if event.get("remaining", left) != left:
                return "missing"
            if qty:
                fees += commission(qty)
        # A plan stop moves all remaining units to exit_qty. Underlying exits do not.
        if end <= last or left != plan["remaining"] + plan.get("exit_qty", 0):
            return "missing"
        if _price(plan["spent"]) != cost:
            return "missing"
        proceeds += left * _price(leg["exit"]) * 100
        fees += commission(left)
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return "missing"
    gross = proceeds - cost
    return Score(gross, gross - (proceeds + cost) * Decimal("0.01") - 2 * bought, fees)


def _entries(state: dict, counts: Counter):
    books = [state]
    trend = state.get("trend")
    if trend and trend.get("delivery") == "channels" and "owner_id" not in trend:
        books.append(trend)
    seen = set()
    for book in books:
        receipts = book.get("receipts", {})
        for i, trade in enumerate(book.get("trades", [])):
            if trade.get("etf_shadow") or trade.get("opening_shadow"):
                continue
            policy = (trade.get("plan") or {}).get("policy")
            if not isinstance(policy, str) or not policy or trade.get("proxy"):
                continue
            receipt = receipts.get(f"entry{i}")
            if trade.get("missed_entry") or type(receipt) is not int or receipt <= 0:
                counts["undelivered"] += 1
                continue
            # Both ledgers share a Discord entry ID only for identical signals.
            if receipt in seen:
                counts["shared"] += 1
                continue
            seen.add(receipt)
            # Dynamic and fixed-duration signals share the risk30 premium policy.
            group = DYNAMIC_HOLD if trade.get("hold_rule") == DYNAMIC_HOLD else policy
            yield group, trade, bool(book.get("finished") or state.get("finished"))


def _summary(label: str, scores: list[Score]) -> str:
    if not scores:
        return f"{label} · 胜率 — · 毛额 — · 加压后 — · 估算佣金 — · 扣佣后 — · 扣佣胜率 —"
    rate = sum(s.gross > 0 for s in scores) / len(scores)
    net_rate = sum(s.net > 0 for s in scores) / len(scores)
    return (
        f"{label} · 胜率 {rate:.2%} · 毛额 {sum(s.gross for s in scores):+,.2f}"
        f" · 加压后 {sum(s.stressed for s in scores):+,.2f}"
        f" · 估算佣金 {sum(s.fees for s in scores):,.2f}"
        f" · 扣佣后 {sum(s.net for s in scores):+,.2f} · 扣佣胜率 {net_rate:.2%}"
    )


def _compare_30(entries) -> list[str]:
    """Match both 30% controls directly, including decisions that chose to exit."""
    pairs, hits = [], []
    scored = added = 0
    for day, _, trade, finished in entries:
        legs = comparison_legs(trade)
        if "score30" not in legs:
            continue
        candidate = legs["score30"]
        base = _score(day, trade, legs.get("base30"), finished)
        score = _score(day, trade, candidate, finished)
        if not isinstance(base, Score) or not isinstance(score, Score):
            continue
        pairs.append((base, score))
        decision = candidate.get("decision")
        if isinstance(decision, dict) and decision.get("action") in ("ADD", "EXIT"):
            hits.append((base, score))
            scored += type(decision.get("score")) is int
            added += decision["action"] == "ADD"

    lines = [
        "",
        f"30% 方案专项 · 共同定价 {len(pairs)} 笔 · 配对触发 {len(hits)} 笔"
        f" · 已评分 {scored} 笔 · 触发后加仓 {added} 笔",
    ]
    for label, sample in (("全部配对", pairs), ("仅触发配对", hits)):
        if not sample:
            continue
        lines.extend(
            [
                _summary(f"{label} · 初始止损 30%", [a for a, _ in sample]),
                _summary(f"{label} · 重新评分", [b for _, b in sample]),
                f"{label} · 重评版减原版 {sum(b.gross - a.gross for a, b in sample):+,.2f}"
                f" · 扣佣后差额 {sum(b.net - a.net for a, b in sample):+,.2f}",
            ]
        )
    return lines


def summarize(rows: Sequence[tuple[date, dict]]) -> str:
    counts = Counter()
    groups = defaultdict(list)
    for day, state in rows:
        for key, trade, finished in _entries(state, counts):
            groups[key].append((day, _score(day, trade, trade, finished), trade, finished))

    lines = [
        "AXIS · 期权方案配对观察（美元）",
        "按计划张数和买卖报价统计加仓、分批减仓和退出。胜率按毛额大于零计算。",
        "报价已含买卖价差。按 Moomoo 加拿大美股期权每张 0.65 美元、每笔最低 1 美元估算佣金，"
        "不含第三方费用。扣佣胜率按扣佣后金额大于零计算。",
        "仅比较共同定价的信号。加压后单独从毛额扣每侧金额的 1% 和每张 1 美元。结果不代表实际成交。",
        f"独立入场 {sum(map(len, groups.values()))} · 合并重复 {counts['shared']}"
        f" · 未投递或已删除 {counts['undelivered']}",
    ]
    for idx, (key, entries) in enumerate(groups.items(), 1):
        days = {e[0] for e in entries}
        comparisons = {name for _, _, t, _ in entries for name in comparison_legs(t)}
        label = "动态续持 · 15 分钟复核" if key == DYNAMIC_HOLD else LABELS.get(key, f"其他 {idx}")
        lines.extend(
            [
                "",
                f"正式方案 · {label} · 覆盖 {min(days)} 至 {max(days)}"
                f" · {len(days)} 个入场日 · {len(entries)} 笔",
            ]
        )
        if "score30" in comparisons:
            lines.extend(_compare_30(entries))
        if not comparisons:
            lines.append("缺少对照记录")
        if key == "risk20":
            # Historical alerts predate the new controls. Do not flag them as missing.
            comparisons.update(LABELS.keys() - {key} - NEW_CONTROLS)
            if not NEW_CONTROLS.isdisjoint(comparisons):
                comparisons.update(NEW_CONTROLS)
        elif key in NEW_CONTROLS:
            comparisons.update(LABELS.keys() - {key})
        if key == DYNAMIC_HOLD:
            # Show the matched former live plan first, even if its quote was lost.
            order = ["risk30", *sorted((comparisons | LABELS.keys()) - {"risk30"})]
        else:
            order = sorted(comparisons)
        for i, name in enumerate(order, 1):
            label = LABELS.get(name, f"其他 {i}")
            if key == DYNAMIC_HOLD and name == "risk30":
                label += " · 原方案最长 15 分钟"
            main, alt = [], []
            statuses = Counter()
            for day, first, trade, finished in entries:
                controls = comparison_legs(trade)
                if key == "risk20" and name in NEW_CONTROLS and NEW_CONTROLS.isdisjoint(controls):
                    continue
                leg = controls.get(name)
                other = _score(day, trade, leg, finished)
                if "missing" in (first, other):
                    statuses["missing"] += 1
                elif "open" in (first, other):
                    statuses["open"] += 1
                else:
                    main.append(first)
                    alt.append(other)
            diff = sum(b.gross - a.gross for a, b in zip(main, alt, strict=True))
            net_diff = sum(b.net - a.net for a, b in zip(main, alt, strict=True))
            lines.extend(
                [
                    "",
                    f"对照 · {label} · 配对 {len(main)}"
                    f" · 跟踪中 {statuses['open']} · 缺数据 {statuses['missing']}",
                    _summary("正式", main),
                    _summary("对照", alt),
                    f"对照减正式 {diff:+,.2f} · 扣佣后差额 {net_diff:+,.2f}"
                    if main
                    else "对照减正式 — · 扣佣后差额 —",
                ]
            )
    return "\n".join(lines)


async def run(start: date, end: date) -> str:
    settings = Settings.load(ROOT)
    if settings.discord_guild_id != GUILD_ID:
        raise ValueError("服务器不匹配")
    db = Database(settings.require_database_url())
    try:
        rows = await read_sessions(db, start, end)
    finally:
        await db.dispose()
    return f"查询范围（美东，含首尾）{start} 至 {end}\n{summarize(rows)}"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--from", dest="start", type=date.fromisoformat, help="默认截至结束日的 30 天"
    )
    parser.add_argument("--to", dest="end", type=date.fromisoformat, help="默认美东今天")
    args = parser.parse_args(argv)
    end = args.end or datetime.now(ET).date()
    start = args.start or end - timedelta(days=29)
    if end < start:
        parser.error("截止日期不能早于开始日期")
    try:
        print(asyncio.run(run(start, end)))
    except Exception as exc:
        print(f"读取期权对照失败（{type(exc).__name__}）", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
