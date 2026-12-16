"""Offline W1 / TREND opening filters, underlying shares only.

Run .venv/bin/python -B -m scripts.flow_opening_replay in the project root.
Reads the frozen FLOW snapshots. No broker, account, option quotes or delivery.
"""

from __future__ import annotations

import csv
import hashlib
import json
from collections import Counter
from datetime import date, datetime, time, timedelta
from pathlib import Path

from app.services.flow import eligible
from app.services.flow_opening import opening_snapshot
from app.services.flow_opening_rules import END, ETFS, LABELS, MODES, allowed, entry_context
from app.services.flow_strategy import Bar, _sessions, equity_cost_ok
from app.services.flow_weighted import (
    ACTIVE,
    MIN_BREAKOUT_VOLUME,
    TREND,
    Plan,
    breakout_volume,
    candidates,
    detect_weighted,
)
from app.services.trading_calendar import ET, TradingCalendarService
from scripts.flow_weighted_backtest import DATA, resolve

OUT = DATA.parent / "gap_video_research"
PLANS = {"W1": ACTIVE, "TREND": TREND}
SPLIT = 50
START = time(9, 51)


def read_chunk(path: Path, digest: str) -> dict[date, list[Bar]]:
    if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
        raise ValueError(f"Snapshot digest changed: {path}")
    with path.open(newline="", encoding="utf-8") as f:
        reader = csv.reader(f)
        if next(reader) != ["time", "open", "high", "low", "close", "volume"]:
            raise ValueError(f"Unexpected columns: {path}")
        rows = []
        for stamp, *values in reader:
            ts = datetime.fromisoformat(stamp)
            if ts.tzinfo is None or ts.utcoffset() != ts.astimezone(ET).utcoffset():
                raise ValueError(f"Expected Eastern timestamps: {stamp}")
            rows.append(Bar(ts, *map(float, values)))
    good = _sessions(rows, complete=True)
    if not good or sum(map(len, good.values())) != len(rows):
        raise ValueError(f"Incomplete or malformed regular session: {path}")
    return good


def history():
    frozen = DATA / "blackbox-20261212"
    traces = {symbol: {} for symbol in ETFS}
    for name in ("early", "recent"):
        manifest = json.loads((frozen / f"{name}.json").read_text())
        for symbol in ETFS:
            folder = (
                frozen / "earlier/var/flow"
                if name == "early"
                else DATA / ("cross-asset-20261212" if symbol == "GLD" else "mtf-inputs-20261212")
            )
            chunk = read_chunk(folder / f"{symbol}.csv", manifest["hashes"][symbol])
            if set(chunk) & traces[symbol].keys():
                raise ValueError(f"Overlapping snapshots: {symbol}")
            traces[symbol].update(chunk)
    days = list(traces[ETFS[0]])
    calendar = TradingCalendarService()
    if len(days) != 250 or any(list(view) != days for view in traces.values()):
        raise ValueError("Expected the same 250 sessions across ETFs")
    for before, after in zip(days[:-1], days[1:], strict=True):
        if calendar.next_trading_day(before + timedelta(days=1)) != after:
            raise ValueError(f"Missing session after {before}")
    return days, traces


def morning(rows: list[Bar], previous: list[Bar], plan: Plan, symbol: str):
    # Production applies the ETF equity cost gate before TREND detection and
    # after budget selection for W1. Apply the final gate to both in replay.
    for item in candidates(rows[:120], plan.family, require_equity_cost=plan == TREND):
        signal = item.qualified(plan)
        if signal is None or not START <= signal.ts.time() <= END:
            continue
        prefix = rows[: item.index + 1]
        if detect_weighted(prefix, plan, require_equity_cost=plan == TREND) != signal:
            raise ValueError(f"Prefix signal mismatch at {signal.ts}")
        rvol = breakout_volume(prefix, item.index)
        if rvol < MIN_BREAKOUT_VOLUME:
            continue
        if not equity_cost_ok(signal.reference, abs(signal.reference - signal.stop)):
            continue
        closed = prefix[: len(prefix) // 5 * 5]
        snapshot = opening_snapshot(closed, previous, closed[-1].ts)
        if snapshot != opening_snapshot(prefix, previous, signal.ts):
            raise ValueError(f"Partial 5m bar changed opening assessment at {signal.ts}")
        context = entry_context(symbol, signal.direction, signal.ts, {symbol: snapshot})
        label = context["relation"] if context else "neutral"
        # Resolve only after the causal decision has been frozen for all four modes.
        result = resolve(rows, item, plan.hold)
        yield {
            "ts": signal.ts.isoformat(),
            "side": signal.direction,
            "score": item.score(plan.profile),
            "rvol": round(rvol, 6),
            "asof": closed[-1].ts.isoformat(),
            "label": label,
            "reference": signal.reference,
            "stop": signal.stop,
            "target": signal.target,
            "entry": result["entry"] if result else None,
            "exit": result["exit"] if result else None,
            "exit_at": rows[result["end"]].ts.isoformat() if result else None,
            "reason": result["reason"] if result else "SKIP_ENTRY",
            "net": result["net"] if result else None,
            "stress": result["stress"] if result else None,
        }


def select(items: list[dict], mode: str) -> list[bool]:
    """One ETF / day / plan. Filters change the available slots and cooldowns."""
    kept, trades = [], []
    for item in items:
        minute = datetime.fromisoformat(item["ts"])
        # Do not consult an open position's eventual P&L to make a decision.
        ready = not trades or datetime.fromisoformat(trades[-1]["exit_at"]) <= minute
        take = (
            allowed(mode, item["label"])
            and ready
            and eligible(trades, minute)
            and sum(row["side"] == item["side"] for row in trades) < 2
            and item["entry"] is not None
        )
        if take:
            trades.append(item)
        kept.append(take)
    return kept


def replay(days: list[date], traces: dict) -> list[dict]:
    out = []
    for symbol, by_day in traces.items():
        for prev, day in zip(days[:-1], days[1:], strict=True):
            for name, plan in PLANS.items():
                items = list(morning(by_day[day], by_day[prev], plan, symbol))
                choices = {mode: select(items, mode) for mode in MODES}
                for i, item in enumerate(items):
                    out.append(
                        {
                            "plan": name,
                            "symbol": symbol,
                            "day": day.isoformat(),
                            **item,
                            **{mode: flags[i] for mode, flags in choices.items()},
                        }
                    )
    return sorted(out, key=lambda x: (x["ts"], x["symbol"], x["plan"]))


def stats(items: list[dict], mode: str) -> dict:
    trades = [x for x in items if x[mode]]
    pnl, curve = Counter(), Counter()
    for t in trades:
        pnl[t["day"]] += t["net"]
        curve[t["exit_at"]] += t["net"]
    net = peak = dd = 0.0
    for ts in sorted(curve):
        net += curve[ts]
        peak = max(peak, net)
        dd = max(dd, peak - net)
    n = len(trades)
    count = sum(allowed(mode, x["label"]) for x in items)
    return {
        "mode": mode,
        "candidates": len(items),
        "allowed": count,
        "coverage_pct": round(100 * count / len(items), 2) if items else None,
        "trades": n,
        "trade_days": len(pnl),
        "new_after_filter": sum(not t["base"] for t in trades),
        "win_pct": round(100 * sum(t["net"] > 0 for t in trades) / n, 2) if n else None,
        "net": round(net, 2),
        "avg": round(net / n, 2) if n else None,
        "dd": round(dd, 2),
        "stress": round(sum(x["stress"] for x in trades), 2),
        "without_best_day": round(net - max(pnl.values()), 2) if n else None,
        **{f"n_{k}": sum(t["reason"] == k for t in trades) for k in ("TP", "SL", "TIME")},
        **{f"c_{k}": sum(x["label"] == k for x in items) for k in sorted(LABELS)},
    }


def summarize(items: list[dict], days: list[date]):
    for period, span in (("all", days[1:]), ("early", days[1:-SPLIT]), ("late", days[-SPLIT:])):
        start, end = span[0].isoformat(), span[-1].isoformat()
        for plan in PLANS:
            scoped = [x for x in items if x["plan"] == plan and start <= x["day"] <= end]
            for symbol in ("all", *ETFS):
                data = [x for x in scoped if symbol == "all" or x["symbol"] == symbol]
                for mode in MODES:
                    yield {
                        "plan": plan,
                        "period": period,
                        "start": start,
                        "end": end,
                        "symbol": symbol,
                        **stats(data, mode),
                    }


def save_csv(name: str, rows: list[dict]) -> None:
    with (OUT / name).open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)


def main():
    days, traces = history()
    items = replay(days, traces)
    report = list(summarize(items, days))
    OUT.mkdir(parents=True, exist_ok=True)
    save_csv("flow_opening_candidates.csv", items)
    save_csv("flow_opening_summary.csv", report)
    for row in report:
        if row["symbol"] == "all":
            print(row)


if __name__ == "__main__":
    main()
