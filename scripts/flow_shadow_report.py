"""只读汇总 AXIS 的股票和 ETF 代理前向模拟。"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections import Counter
from collections.abc import Sequence
from datetime import date, datetime
from math import fsum, isfinite
from pathlib import Path

from sqlalchemy import select, text

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.config import Settings  # noqa: E402
from app.db.models import FlowSession  # noqa: E402
from app.db.session import Database  # noqa: E402
from app.services.flow_shadow import PLANS  # noqa: E402
from app.services.flow_weighted import ACTIVE  # noqa: E402
from app.services.trading_calendar import ET  # noqa: E402

GUILD_ID = 1543309921066684567
DEFAULT_START = date(2026, 12, 14)
PROFILES = {"equal": "等权", "impulse": "动量加权"}


async def read_sessions(db: Database, start: date, end: date) -> list[tuple[date, dict]]:
    query = (
        select(FlowSession.session_date, FlowSession.payload["shadow"])
        .where(
            FlowSession.guild_id == GUILD_ID,
            FlowSession.session_date.between(start, end),
        )
        .order_by(FlowSession.session_date)
    )
    async with db.session() as session:
        if session.get_bind().dialect.name == "postgresql":
            await session.execute(text("SET TRANSACTION READ ONLY"))
        return [(day, shadow) for day, shadow in await session.execute(query) if shadow]


def _amount(values: list) -> str:
    if not values or any(v is None or not isfinite(v) for v in values):
        return "—"
    return f"{fsum(values):+,.2f}"


def summarize(rows: Sequence[tuple[date, dict]]) -> str:
    lines = [
        "AXIS · 股票和 ETF 代理前向模拟（美元）",
        "仅统计已平仓模拟，盈利按净额大于零计算。加压净额采用双倍滑点。",
        "覆盖天数包含有行情但未触发的日期，盘中统计可能未结算。结果不代表期权或实盘收益。",
    ]
    for day, shadow in rows:
        if shadow["date"] != day.isoformat():
            raise ValueError("交易日与模拟记录不一致")
    for plan in PLANS:
        days = []
        trades = []
        for day, shadow in rows:
            if plan.key not in shadow["plans"]:
                continue
            matches = [t for t in shadow["trades"] if t["plan"] == plan.key]
            if matches or any(shadow["minutes"].values()):
                days.append(day)
                trades.extend(matches)
        counts = Counter(t["status"] for t in trades)
        closed = [t for t in trades if t["status"] == "closed"]
        net = [t["net"] for t in closed]
        winners = sum(value > 0 for value in net)
        rate = f"{winners / len(net):.2%}" if net else "—"
        stress = _amount([t.get("stress") for t in closed])
        coverage = f"{min(days)} 至 {max(days)}" if days else "—"
        role = "当前基准" if plan == ACTIVE else "对照"
        lines.extend(
            [
                "",
                f"{role} · {plan.label} · {PROFILES[plan.profile]}",
                f"覆盖 {coverage} · {len(days)} 天 · 已平仓 {len(net)} 笔 · "
                f"盈利 {winners} 笔 · 胜率 {rate}",
                f"净额 {_amount(net)} · 加压净额 {stress} · 持仓 {counts['open']} · "
                f"待入场 {counts['pending']} · 缺失 {counts['missing']} · 跳过 {counts['skipped']}",
            ]
        )
    return "\n".join(lines)


async def run(start: date, end: date | None) -> str:
    settings = Settings.load(ROOT)
    if settings.discord_guild_id != GUILD_ID:
        raise ValueError("服务器不匹配")
    db = Database(settings.require_database_url())
    try:
        rows = await read_sessions(db, start, end or datetime.now(ET).date())
    finally:
        await db.dispose()
    window = f"{start} 至 {end}" if end else f"自 {start} 起"
    return f"查询范围（美东，含首尾）{window}\n{summarize(rows)}"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--from",
        "--start",
        dest="start",
        type=date.fromisoformat,
        default=DEFAULT_START,
        help=f"美东开始日期，默认 {DEFAULT_START}",
    )
    parser.add_argument(
        "--to", "--end", dest="end", type=date.fromisoformat, help="美东截止日期，默认今天"
    )
    args = parser.parse_args(argv)
    if args.end and args.end < args.start:
        parser.error("截止日期不能早于开始日期")
    try:
        print(asyncio.run(run(args.start, args.end)))
    except Exception as exc:
        # Connection errors may contain credentials. Do not print their messages.
        print(f"读取模拟记录失败（{type(exc).__name__}）", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
