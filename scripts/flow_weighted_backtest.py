"""Deterministic 230-session stock-proxy comparison for private FLOW delivery testing."""

from __future__ import annotations

# ruff: noqa: E402
import csv
import hashlib
import json
import sys
from collections import Counter
from dataclasses import asdict, replace
from datetime import date, datetime
from itertools import product
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.services.flow_strategy import (
    COOLDOWN_MINUTES,
    MAX_LOSSES,
    MAX_TRADES,
    NOTIONAL,
    Bar,
    _cost,
    _sessions,
    exit_check,
)
from app.services.flow_universe import coverage_symbols
from app.services.flow_weighted import FACTORS, FAMILIES, WEIGHTS, Plan, candidates, detect_weighted
from app.services.trading_calendar import ET

SYMBOLS = coverage_symbols(date(2026, 12, 12))
DATA = ROOT / "var/flow"
DEST = DATA / "weighted-20261212"
INTERVALS = {
    "early": (0, 90),
    "middle": (90, 170),
    "train": (0, 170),
    "check": (170, 230),
    "full": (0, 230),
}


def load():
    days = []
    series = {}
    for tag in ("early", "recent"):
        info = json.loads((DATA / "blackbox-20261212" / (tag + ".json")).read_text())
        days += info["days"]
        for sym in SYMBOLS:
            folder = (
                "blackbox-20261212/earlier/var/flow"
                if tag == "early"
                else ("cross-asset-20261212" if sym == "GLD" else "mtf-inputs-20261212")
            )
            path = DATA / folder / (sym + ".csv")
            if hashlib.sha256(path.read_bytes()).hexdigest() != info["hashes"][sym]:
                raise ValueError("Unexpected history digest")
            with path.open() as fp:
                reader = csv.reader(fp)
                next(reader)
                rows = [
                    Bar(datetime.fromisoformat(row[0]).astimezone(ET), *map(float, row[1:]))
                    for row in reader
                ]
            good = _sessions(rows, complete=True)
            assert [d.isoformat() for d in good][10:] == info["days"]
            series.setdefault(sym, []).extend(list(good.values())[10:])
    assert len(days) == 230 and days == sorted(set(days))
    return series


def resolve(rows, c, hold, delay=0):
    i = c.index
    if i + 1 + delay >= len(rows):
        return None
    s = c.signal
    if delay and exit_check(s, rows[i + 1]):
        return None
    i += delay
    px = rows[i + 1].open
    if not ((px - s.stop) * (px - s.target) < 0):
        return None
    qty = int(NOTIONAL / px)
    if not qty:
        return None
    side = 1 if s.direction == "CALL" else -1
    sig = replace(s, ts=rows[i].ts, max_minutes=hold)
    for j in range(i + 1, min(len(rows), i + hold + 1)):
        out = exit_check(sig, rows[j])
        if out:
            price, reason = out
            net = qty * (price - px) * side - _cost(qty, px, price)
            return dict(
                entry=px,
                exit=price,
                reason=reason,
                net=net,
                stress=net - qty * (px + price) * 0.0001,
                end=j,
            )
    raise RuntimeError("unresolved position")


def daily(rows, group, plan, delay=0):
    losses = n = allow = 0
    counts = Counter()
    for c, scores, fills in group:
        d = c.signal.direction
        if n >= MAX_TRADES or losses >= MAX_LOSSES:
            break
        if c.index < allow or counts[d] >= 2 or scores[plan.profile] < plan.minimum:
            continue
        result = resolve(rows, c, plan.hold, delay) if delay else fills[plan.hold]
        if result is None:
            continue
        n += 1
        counts[d] += 1
        losses += int(result["net"] < 0)
        allow = result["end"] + COOLDOWN_MINUTES
        yield dict(
            ts=c.signal.ts.isoformat(), index=c.index, side=d, score=scores[plan.profile], **result
        )


def metrics(rows):
    n = len(rows)
    symbols = Counter(t["symbol"] for t in rows)
    pnl = Counter()
    byticker = Counter()
    curve = Counter()
    for t in rows:
        pnl[t["day"]] += t["net"]
        byticker[t["symbol"]] += t["net"]
        curve[t["day"], t["end"]] += t["net"]
    net = sum(pnl.values())
    stress = sum(t["stress"] for t in rows)
    winning = sum(t["net"] > 0 for t in rows)
    bal = peak = dd = 0.0
    for k in sorted(curve):
        bal += curve[k]
        peak = max(peak, bal)
        dd = max(dd, peak - bal)
    return dict(
        n=n,
        days=len(pnl),
        symbols=len(symbols),
        largest_share=round(max(symbols.values()) / n, 4) if n else None,
        wins=winning,
        win_pct=round(100 * winning / n, 2) if n else None,
        net=round(net, 2),
        mean=round(net / n, 3) if n else None,
        dd=round(dd, 2),
        stress=round(stress, 2),
        stress_mean=round(stress / n, 4) if n else None,
        ex_best_day=round(net - max(pnl.values()), 2) if n else None,
        ex_amd=round(net - byticker["AMD"], 2),
    )


def rank(parts):
    # Selection uses only the first 170 days. No final-period performance here.
    a, b, t = (parts[k] for k in ("early", "middle", "train"))
    if (
        min(a["n"], b["n"]) < 15
        or t["n"] < 60
        or t["days"] < 40
        or t["symbols"] < 4
        or t["largest_share"] > 0.70
    ):
        return None
    return min(a["stress_mean"], b["stress_mean"]), t["stress_mean"], -t["dd"]


def save(name, rows):
    with (DEST / name).open("w", newline="", encoding="utf-8-sig") as fp:
        w = csv.DictWriter(fp, fieldnames=rows[0])
        w.writeheader()
        w.writerows(rows)


def replay(series):
    plans = [Plan(*p) for p in product(FAMILIES, WEIGHTS, (65, 80), (10, 15))]
    ledger = {p: [] for p in plans}
    check_rows = []

    def phase(lo, hi, selected):
        for family in FAMILIES:
            versions = [p for p in plans if p.family == family]
            for symbol in SYMBOLS:
                for day in range(lo, hi):
                    bars = series[symbol][day]
                    items = [
                        (
                            x,
                            {k: x.score(k) for k in WEIGHTS},
                            {h: resolve(bars, x, h) for h in (10, 15)},
                        )
                        for x in candidates(bars, family)
                    ]
                    if not items:
                        continue
                    for p in versions:
                        ledger[p].extend(
                            dict(day=day, symbol=symbol, **t) for t in daily(bars, items, p)
                        )
                    if selected in versions:
                        check_rows.extend(
                            dict(day=day, symbol=symbol, **t)
                            for t in daily(bars, items, selected, 1)
                        )

    def partial(p, period):
        lo, hi = INTERVALS[period]
        return metrics([r for r in ledger[p] if lo <= r["day"] < hi])

    phase(0, 170, None)
    eligible = {}
    for p in plans:
        choice = rank({s: partial(p, s) for s in ("early", "middle", "train")})
        if choice is not None:
            eligible[p] = choice
    if not eligible:
        raise ValueError("No selection meeting breadth requirements")
    selected = max(eligible, key=eligible.get)
    print("training lock", selected.key, len(eligible), eligible[selected], flush=True)
    phase(170, 230, selected)
    results = []
    for p in plans:
        for period in INTERVALS:
            results.append(
                dict(
                    **asdict(p),
                    sample=period,
                    selected=p == selected,
                    training_rank=eligible[p][0] if p in eligible else None,
                    **partial(p, period),
                )
            )
    save("comparison.csv", results)
    trades = sorted(ledger[selected], key=lambda t: (t["ts"], t["symbol"]))
    save("selected.csv", trades)
    save(
        "symbols.csv",
        [
            dict(
                symbol=sym,
                sample=period,
                **metrics([t for t in trades if t["symbol"] == sym and start <= t["day"] < end]),
            )
            for sym in SYMBOLS
            for period, (start, end) in INTERVALS.items()
        ],
    )
    for t in trades:
        # Re-evaluate with only the prefix actually visible to the live detector.
        signal = detect_weighted(series[t["symbol"]][t["day"]][: t["index"] + 1], selected)
        assert signal and t["ts"] == signal.ts.isoformat() and t["side"] == signal.direction
        assert f"{t['score']}/100" in signal.reason
    demo = next(
        t for t in reversed(trades) if t["day"] >= 170 and t["symbol"] not in ("SPY", "GLD", "QQQ")
    )
    meta = dict(symbol=demo["symbol"], date=demo["ts"][:10], ts=demo["ts"])
    (DEST / "demo.json").write_text(json.dumps(meta, indent=2))
    stats = dict(
        selected=selected.key,
        profile=dict(zip(FACTORS, WEIGHTS[selected.profile], strict=True)),
        variants=len(plans),
        eligible=len(eligible),
        prefix_checks=len(trades),
        delay_check=metrics(check_rows),
        periods={p: partial(selected, p) for p in INTERVALS},
    )
    (DEST / "selection.json").write_text(json.dumps(stats, indent=2, ensure_ascii=False))
    print(json.dumps(stats, ensure_ascii=False))


if __name__ == "__main__":
    DEST.mkdir(parents=True, exist_ok=True)
    replay(load())
