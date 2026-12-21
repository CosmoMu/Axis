"""Read-only FLOW comparisons for the owner's local after-close check."""

from __future__ import annotations

import argparse
import asyncio
import json
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

from app.config import Settings
from app.db.session import Database
from app.services.flow import EQUITY_RULE, ETF_RULE, LIVE_ETFS, comparison_legs
from app.services.flow_etf_review import _summary
from app.services.flow_plan import POLICIES
from app.services.flow_universe import valid_root
from app.services.trading_calendar import ET, TradingCalendarService
from scripts.flow_option_comparison import GUILD_ID, LABELS, read_sessions

WINDOW = 20
MIN_DAYS = 5
MIN_TRADES = 10
ENTRY = {"first_shadow": "开盘首破", "trend_shadow": "区间突破动量"}


def _eligible(day, state):
    trend = state.get("trend", {})
    watch = state.get("etf_watch", {})
    enabled = watch.get("equity_since")
    return bool(
        enabled
        and datetime.fromisoformat(enabled).astimezone(ET)
        <= datetime(day.year, day.month, day.day, 9, 51, tzinfo=ET)
        and state.get("finished")
        and trend.get("finished")
        and trend.get("delivery") == "channels"
        and "owner_id" not in trend
        and watch.get("review", {}).get("auto_switch") is False
        and all(
            book.get("observed") == book.get("expected")
            and book.get("expected")
            and not book.get("errors")
            and not book.get("incomplete")
            for book in (state, trend)
        )
    )


def _collect(state, rule):
    live, shadow = [], defaultdict(list)
    receipts = set()
    for book, key in ((state, "first_shadow"), (state["trend"], "trend_shadow")):
        for i, trade in enumerate(book["trades"]):
            symbol = trade.get("symbol", "")
            if (
                not isinstance(symbol, str)
                or not valid_root(symbol)
                or (symbol in LIVE_ETFS) != (rule == ETF_RULE)
            ):
                continue
            if trade.get("proxy") or trade.get("opening_shadow"):
                continue
            if trade.get("etf_shadow"):
                shadow[key].append(trade)
            elif book is state["trend"] and trade.get("entry_rule") == rule:
                receipt = book.get("receipts", {}).get(f"entry{i}")
                if type(receipt) is not int or receipt <= 0 or trade.get("missed_entry"):
                    continue
                if receipt not in receipts:
                    receipts.add(receipt)
                    live.append(trade)
    return live, shadow


def _paired(primary, policy):
    # Missing legs stay in the denominator when checking for gaps.
    return [{**comparison_legs(t).get(policy, {}), "entry": t["entry"]} for t in primary]


def _metrics(trades):
    summary = _summary(trades)
    return {
        k: summary[k]
        for k in ("samples", "settled", "net_wins", "net_win_pct", "net_usd", "max_drawdown_usd")
    }


def _compare(pairs):
    # An unpriced leg excludes the same day from both sides. Never infer a
    # profitable exit or treat a lost quote as a flat day.
    front, control = [], []
    days = omitted = 0
    for current, alternative in pairs:
        if any(_summary(rows)["settled"] != len(rows) for rows in (current, alternative)):
            omitted += 1
            continue
        days += 1
        front.extend(current)
        control.extend(alternative)
    a, b = _metrics(front), _metrics(control)
    ahead = (
        days >= MIN_DAYS
        and days >= 0.8 * len(pairs)
        and min(a["settled"], b["settled"]) >= MIN_TRADES
        and b["net_usd"] > a["net_usd"]
        and b["max_drawdown_usd"] <= a["max_drawdown_usd"]
    )
    return dict(days=days, omitted=omitted, front=a, control=b, ahead=ahead)


def compare(rows):
    days = [(d, s) for d, s in rows[-WINDOW:] if _eligible(d, s)]
    comparisons = {}
    for group, rule in (("SPY+QQQ", ETF_RULE), ("个股", EQUITY_RULE)):
        ledgers = [_collect(s, rule) for _, s in days]
        for key, label in ENTRY.items():
            comparisons[f"{group} / 入场 / {label}"] = _compare(
                [(live, shadow[key]) for live, shadow in ledgers]
            )
        for policy in POLICIES:
            label = "原固定时限 15 分钟" if policy == "risk30" else LABELS[policy]
            comparisons[f"{group} / 退出 / {label}"] = _compare(
                [(live, _paired(live, policy)) for live, _ in ledgers]
            )
    # LOTTO has a different horizon and a single-contract budget. Report separately.
    lotto = [
        dict(item, exit=item.get("bid"), exit_at=item.get("quote_at"))
        for _, s in days
        if (item := s.get("spy_lotto", {})).get("shadow") and item.get("entry")
    ]
    return dict(
        sessions=[str(day) for day, _ in days],
        leads={key: record for key, record in comparisons.items() if record["ahead"]},
        comparisons=comparisons,
        lotto=_metrics(lotto),
        auto_switch=False,
    )


async def run(runtime, now):
    calendar = TradingCalendarService()
    day = now.astimezone(ET).date()
    if not calendar.is_trading_day(day) or now < calendar.session_close(day):
        return {"status": "no_close"}
    settings = Settings.load(runtime)
    if settings.discord_guild_id != GUILD_ID:
        raise ValueError("Wrong guild")
    db = Database(settings.require_database_url())
    try:
        rows = await read_sessions(db, day - timedelta(days=65), day)
    finally:
        await db.dispose()
    if not rows or rows[-1][0] != day or not _eligible(*rows[-1]):
        return {"status": "incomplete_or_prelaunch", "session": str(day)}
    current = compare(rows)
    prior = rows[:-1]
    while prior and not _eligible(*prior[-1]):
        prior.pop()
    previous = compare(prior)
    current.update(
        session=str(day),
        status="ready",
        new_leads={k: v for k, v in current["leads"].items() if k not in previous["leads"]},
    )
    return current


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", required=True, type=Path)
    parser.add_argument("--details", action="store_true")
    args = parser.parse_args()
    try:
        result = asyncio.run(run(args.runtime, datetime.now(ET)))
        if not args.details:
            result.pop("comparisons", None)
        print(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2))
    except Exception as exc:
        raise SystemExit(f"只读比较失败（{type(exc).__name__}）") from None
