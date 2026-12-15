"""Compare four separate $1000 shadow accounts. Offline. No order or Discord client."""

from __future__ import annotations

import json
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.integrations.flow_quotes import (  # noqa: E402
    ETF_FUTURES,
    OptionQuote,
    _parse_contract,
    entry_codes,
)
from app.services.flow_composite import score_composite  # noqa: E402
from app.services.flow_portfolio import (  # noqa: E402
    POSITION_CAP,
    PROFILES,
    VARIANTS,
    Ticket,
    account,
    compare,
    comparison_rows,
    daily,
    periods,
    stats,
    write_csv,
)
from app.services.flow_report import html_report  # noqa: E402
from app.services.flow_weighted import (  # noqa: E402
    ACTIVE,
    MIN_BREAKOUT_VOLUME,
    TREND,
    breakout_volume,
    candidates,
)
from app.services.trading_calendar import ET  # noqa: E402
from scripts import flow_entry_replay as replay  # noqa: E402

DATA = ROOT / "var/flow/single"
BEGIN = date(2026, 11, 13)
MIN = timedelta(minutes=1)


@lru_cache(maxsize=256)
def _prices(path):
    return json.loads(path.read_text()) if path else {}


def _opening(path, minute):
    raw = _prices(path).get((minute + MIN).strftime("%Y-%m-%d %H:%M:%S"))
    if isinstance(raw, list):
        raw = raw[0]
    if type(raw) in (float, int) and 0 < raw < float("inf"):
        return raw
    return None


def historical(*, series=None):
    series = series or replay.load()
    files = replay.files()
    for path in (DATA / "prints").glob("US.*-????-??-??.json"):
        if path.name in files:
            raise ValueError("conflicting option history")
        files[path.name] = path
    market = {(sym, b[0].ts.date()): b for sym, days in series.items() for b in days}
    pool = defaultdict(lambda: defaultdict(list))
    audit = Counter()
    seen = set()
    used = set()
    for plan in (ACTIVE, TREND):
        for sym, days in series.items():
            for bars in days:
                d = bars[0].ts.date()
                if d < BEGIN or d > replay.END:
                    continue
                pool[d]
                timeline = {b.ts: b for b in bars}
                for c in candidates(
                    bars, plan.family, require_equity_cost=plan == TREND or sym not in ETF_FUTURES
                ):
                    s = c.qualified(plan)
                    if not s or s.ts >= bars[-1].ts - 5 * MIN:
                        continue
                    rvol = breakout_volume(bars, c.index)
                    if rvol < MIN_BREAKOUT_VOLUME:
                        continue
                    identity = (sym, s.ts, s.direction, s.stop, s.target)
                    if identity in seen:
                        continue
                    seen.add(identity)
                    audit["triggers"] += 1
                    scores = score_composite(
                        s,
                        bars,
                        technical=c.score(plan.profile),
                        symbol=sym,
                        market={key: market.get((key, d), []) for key in ("SPY", "QQQ")},
                    )
                    expiries = [None]
                    if sym in ("SPY", "QQQ"):
                        nxt = next((b[0].ts.date() for b in days if b[0].ts.date() > d), None)
                        if nxt and nxt.weekday() != 4:
                            expiries.append(nxt)
                    contracts = dict.fromkeys(
                        code
                        for exp in expiries
                        for code in entry_codes(sym, s.direction, s.reference, d, expiry=exp)
                    )
                    priced = False
                    picks = []
                    for code in contracts:
                        path = files.get(f"{code}-{d}.json")
                        if path is None:
                            audit["uncached_keys"] += 1
                            continue
                        price = _opening(path, s.ts)
                        if price is None:
                            continue
                        priced = True
                        meta = _parse_contract(code, d)
                        if not 0.50 <= price <= POSITION_CAP / 100:
                            continue
                        rank = abs(meta[2] - s.reference) / s.reference
                        picks.append((rank, code, price, path, meta))
                    if not picks:
                        audit["outside_budget" if priced else "no_print"] += 1
                        continue
                    audit["affordable"] += 1
                    # Carry all quotes into the selector. Room for a second symbol depends
                    # on the first symbol's premium and can change the affordable strike.
                    for rank, code, price, path, meta in picks:
                        used.add(path)
                        quotes = {}
                        for j in range(1, s.max_minutes + 6):
                            tick = s.ts + MIN * j
                            px = _opening(path, tick)
                            if px is not None:
                                quotes[tick] = OptionQuote(
                                    code, px, px, tick + timedelta(seconds=30), *meta
                                )
                        pool[d][s.ts].append(
                            Ticket(
                                sym, s, code, price, rvol, rank, scores.components, timeline, quotes
                            )
                        )
    audit["contract_days"] = len(used)
    return pool, dict(audit)


def backtest():
    output = DATA / "slots-300-500"
    output.mkdir(parents=True, exist_ok=True)
    pool, audit = historical()
    print(min(pool), max(pool), len(pool), audit, flush=True)
    (output / "coverage.json").write_text(json.dumps(audit))
    summary, table, ledger, by_day = [], [], [], []
    sections = []
    for name in PROFILES:
        for mode, strict, lag, title in (
            ("strict", True, 0, "逐分钟有价"),
            ("sparse", False, 0, "允许中途缺价"),
            ("delayed", False, 5, "触发离场后最多再等 5 分钟"),
        ):
            trades = {v: account(pool, name, variant=v, strict=strict, delay=lag) for v in VARIANTS}
            results = compare({v: stats(rows) for v, rows in trades.items()})
            for v, info in results.items():
                summary.append(dict(mode=mode, profile=name, variant=v, **info))
            if name == "composite":
                print(
                    mode,
                    [
                        (
                            v,
                            info["n"],
                            info["missing"],
                            info["overlaps"],
                            info["net"],
                            info["drawdown"],
                        )
                        for v, info in results.items()
                    ],
                    flush=True,
                )
                sections.append((title, results))
                table.extend(comparison_rows(results, f"{min(pool)} 至 {max(pool)}", title))
                ledger.extend(dict(mode=mode, **row) for items in trades.values() for row in items)
                for day in sorted(pool):
                    today, _ = periods(
                        {
                            v: [row for row in rows if row["ts"][:10] <= str(day)]
                            for v, rows in trades.items()
                        },
                        day,
                    )
                    by_day.extend(comparison_rows(today, str(day), title))
    title = f"持仓对照 · {len(pool)} 个交易日"
    note = (
        f"{min(pool)} 至 {max(pool)}。每组起始 $1,000，单笔上限 $300，合计上限 $500。\n"
        "按分钟成交价近似，缺少历史盘口及希腊字母。"
        "严格口径的未定价仓位持续占用资金。延后离场仅供敏感性分析，缺价期间可能错过保护线。"
    )
    (output / "AXIS-持仓对照.html").write_text(html_report(title, note, sections), encoding="utf-8")
    write_csv(output / "AXIS-逐日对照.csv", by_day)
    # Diagnostic only. Reset buying power daily and show ALL dates, including
    # unmatched ones, so gaps and the selection effect of excluding them stay visible.
    fresh_rows = []
    for day in sorted(pool):
        scores = compare({v: stats(account({day: pool[day]}, variant=v)) for v in VARIANTS})
        complete = all(not x["missing"] for x in scores.values())
        for row in comparison_rows(scores, str(day), "逐分钟有价 · 同日起点 $1,000"):
            fresh_rows.append({"四组当日均无未定价记录": "是" if complete else "否", **row})
    write_csv(output / "AXIS-同日起点.csv", fresh_rows)
    write_csv(output / "comparison.csv", summary)
    write_csv(output / "AXIS-持仓对照.csv", table)
    write_csv(output / "trades.csv", ledger)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--daily", action="store_true")
    parser.add_argument(
        "--journal",
        type=Path,
        default=Path.home() / "Library/Application Support/AXIS/var/flow_journal",
    )
    args = parser.parse_args()
    if args.daily:
        result = daily(args.journal, DATA / "daily", datetime.now(ET))
        print(json.dumps(result, ensure_ascii=False) if result else "No completed session yet")
    else:
        backtest()
