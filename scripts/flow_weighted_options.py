"""Offline check of the selected FLOW ledger against cached option minute opens.

Prices are historical prints, not bid/ask fills. Uncached strikes, dates and
missing minutes stay in the denominator and never contribute to P&L.
"""

from __future__ import annotations

import csv
import json
import math
import sys
from collections import Counter
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.integrations.flow_quotes import contract_code  # noqa: E402
from scripts.flow_backtest import print_result  # noqa: E402
from scripts.flow_weighted_backtest import DATA, DEST, load  # noqa: E402

MINUTE = timedelta(minutes=1)


def cache_index():
    files = {}
    for folder in (DATA, DATA / "mtf-inputs-20261212"):
        for path in folder.glob("US.*-????-??-??.json"):
            previous = files.get(path.name)
            if previous and json.loads(previous.read_text()) != json.loads(path.read_text()):
                raise ValueError(f"Conflicting print caches for {path.name}")
            files[path.name] = path
    if not files:
        raise ValueError("No local option cache")
    days = sorted({p.stem[-10:] for p in files.values()})
    return files, days


def check_trade(trade, series, files, days):
    symbol = trade["symbol"]
    bars = series[symbol][int(trade["day"])]
    i, j = int(trade["index"]), int(trade["end"])
    if not 0 <= i < j < len(bars) or bars[i].ts.isoformat() != trade["ts"]:
        raise ValueError(f"Ledger does not match session for {symbol} {trade['ts']}")
    start, end = bars[i].ts, bars[j].ts
    day = start.date().isoformat()
    # The stock ledger's entry is a later open. Use only the trigger close to pick the strike.
    code = contract_code(symbol, trade["side"], bars[i].close, start.date())
    path = files.get(f"{code}-{day}.json")
    prints = json.loads(path.read_text()) if path else {}
    if not isinstance(prints, dict):
        raise ValueError(f"Invalid print cache for {code} {day}")
    prices = {}
    gaps = []
    for leg, stamp in (("entry", start + MINUTE), ("exit", end + MINUTE)):
        key = stamp.strftime("%Y-%m-%d %H:%M:%S")
        price = prints.get(key)
        if type(price) not in (float, int) or not math.isfinite(price) or price <= 0:
            gaps.append(leg)
            price = None
        prices[f"{leg}_minute"] = stamp.isoformat()
        prices[leg] = price

    result = {"gross": None, "net": None, "stress": None}
    in_window = days[0] <= day <= days[-1]
    if not in_window:
        status = "outside_window"
    elif not path:
        status = "no_contract_day_cache"
    elif not prints:
        status = "empty_cache"
    elif gaps:
        status = "missing_" + "_and_".join(gaps)
    else:
        status = "matched"
        timing = SimpleNamespace(entry_ts=start, exit_ts=end)
        result = print_result(timing, prints)
    return {
        "symbol": symbol,
        "ts": trade["ts"],
        "side": trade["side"],
        "reference": bars[i].close,
        "code": code,
        "exit_trigger": end.isoformat(),
        "reason": trade["reason"],
        "in_window": in_window,
        "status": status,
        **prices,
        **result,
    }


def summarize(rows):
    complete = [r for r in rows if r["status"] == "matched"]
    return {
        "signals": len(rows),
        "matched": len(complete),
        "coverage_pct": round(100 * len(complete) / len(rows), 2) if rows else None,
        "gaps": dict(Counter(r["status"] for r in rows if r["status"] != "matched")),
        "matched_days": len({r["ts"][:10] for r in complete}),
        "matched_symbols": dict(Counter(r["symbol"] for r in complete)),
        **{
            key: {
                "wins": sum(r[key] > 0 for r in complete),
                "usd": round(sum(r[key] for r in complete), 2) if complete else None,
            }
            for key in ("gross", "net", "stress")
        },
    }


def main():
    files, days = cache_index()
    selection = json.loads((DEST / "selection.json").read_text())
    demo = json.loads((DEST / "demo.json").read_text())
    series = load()
    with (DEST / "selected.csv").open(encoding="utf-8-sig", newline="") as fp:
        rows = [check_trade(t, series, files, days) for t in csv.DictReader(fp)]
    if not rows or len(rows) != selection["periods"]["full"]["n"]:
        raise ValueError("Incomplete selected ledger")
    report = {
        "plan": selection["selected"],
        "method": (
            "One contract (100 shares), selected at trigger close. First positive-volume "
            "print in the exact next minute after each decision, no substitutions. "
            "Gross before fees. Net and stress charge $1 per side plus 1% and 2% "
            "per side respectively. Incomplete, nonrandom cache. No bid/ask or fills."
        ),
        "overall": summarize(rows),
        "window": {
            "first": days[0],
            "last": days[-1],
            "cache_dates": len(days),
            "contract_days": len(files),
            **summarize([r for r in rows if r["in_window"]]),
        },
        "demo": next(r for r in rows if r["symbol"] == demo["symbol"] and r["ts"] == demo["ts"]),
    }
    with (DEST / "option-check.csv").open("w", encoding="utf-8-sig", newline="") as fp:
        writer = csv.DictWriter(fp, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)
    output = json.dumps(report, indent=2, allow_nan=False)
    (DEST / "option-check.json").write_text(output + "\n")
    print(output)


if __name__ == "__main__":
    main()
