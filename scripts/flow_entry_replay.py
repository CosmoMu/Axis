"""Offline FLOW entry comparison on fixed Moomoo minute prints. Never contacts OpenD/Discord."""

from __future__ import annotations

# ruff: noqa: E402
import csv
import json
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.integrations.flow_quotes import (
    OptionQuote,
    _budget_rank,
    _parse_contract,
    budget_codes,
    commission,
    entry_codes,
    entry_rank,
    near_codes,
)
from app.services.flow import _due, _observe, _signal_deadline, eligible
from app.services.flow_plan import POLICIES, premium_targets, start_plan
from app.services.flow_strategy import Bar, Signal, _close
from app.services.flow_weighted import (
    ACTIVE,
    MIN_BREAKOUT_VOLUME,
    TREND,
    breakout_volume,
    candidates,
)
from scripts.flow_weighted_backtest import load
from scripts.flow_weighted_options import cache_index

DATA = ROOT / "var/flow/entry-research"
TARGETS = premium_targets(Decimal(1000))
MIN = timedelta(minutes=1)
START = date(2026, 11, 17)
CHECK = date(2026, 12, 7)
END = date(2026, 12, 11)
EXITS = ("risk20", "risk30", "confirm20", "confirm30")


@dataclass
class Trigger:
    symbol: str
    series: list[Bar]
    index: int
    signal: Signal
    rvol: float


def triggers(series, plan=TREND):
    out = []
    for sym, sessions in series.items():
        for rows in sessions:
            if not START <= rows[0].ts.date() <= END:
                continue
            for item in candidates(rows, plan.family):
                sig = item.qualified(plan)
                if not sig or sig.ts >= rows[-1].ts - 5 * MIN:
                    continue
                i = item.index
                out.append(
                    Trigger(
                        sym,
                        rows,
                        i,
                        sig,
                        breakout_volume(rows, i),
                    )
                )
    return sorted(out, key=lambda x: (x.signal.ts, x.symbol))


def files():
    original, _ = cache_index()
    for file in (DATA / "quotes").glob("US.*-????-??-??.json"):
        if file.name in original:
            raise ValueError("overlapping cache")
        original[file.name] = file
    return original


@lru_cache(None)
def prints(path):
    return json.loads(path.read_text()) if path else {}


def observed(path, ts):
    # OpenD labels the minute with its end. Never read a future high/low or impute missing quotes.
    p = prints(path).get((ts + MIN).strftime("%Y-%m-%d %H:%M:%S"))
    return p if type(p) in (float, int) and 0 < p < float("inf") else None


def pick(t, paths, selection):
    s = t.signal
    day = s.ts.date()
    generate = {"near": near_codes, "cost": entry_codes, "old": budget_codes}[selection]
    choices = []
    for code in generate(t.symbol, s.direction, s.reference, day):
        path = paths.get(f"{code}-{day}.json")
        px = observed(path, s.ts)
        if not px or px < 0.50:
            continue
        meta = _parse_contract(code, day)
        if selection in ("near", "cost"):
            rank = entry_rank(
                s.reference, meta[2], px, TARGETS.entry, TARGETS.entry_limit, total=TARGETS.total
            )
        else:
            # With no historical book, apply only the old budget/distance components.
            p = OptionQuote(code, px, px, s.ts, *meta)
            rank = _budget_rank(
                p, s.reference, TARGETS.entry_limit, TARGETS.entry, s, TARGETS.total
            )
        if rank is not None:
            choices.append((rank, code, path, px, meta))
    return (min(choices), len(choices)) if choices else (None, 0)


def replay(t, choice, policy, *, strict=True):
    _, code, path, first, meta = choice
    s = t.signal
    close = _close(s.ts.date())
    # Test the combined 30% floor and two-bar exit without changing live policy keys.
    base = "risk30" if policy == "confirm30" else policy
    reversal = policy == "confirm30" or POLICIES[base].reversal
    state = {
        "entry": first,
        "entry_at": s.ts.isoformat(),
        "signal": {"direction": s.direction},
        "plan": start_plan(first, targets=TARGETS, policy=base),
    }
    prev = t.series[t.index - 20 : t.index]
    side = 1 if s.direction == "CALL" else -1
    edge = max(b.high for b in prev) if side == 1 else min(b.low for b in prev)
    for j in range(t.index + 1, t.index + s.max_minutes + 1):
        b = t.series[j]
        at = b.ts + timedelta(seconds=30)
        _due(
            state,
            s,
            t.series[j - 1 : j + 1],
            b.ts,
            close,
            True,
            edge if reversal else None,
        )
        px = observed(path, b.ts)
        if px is None:
            if not strict and "reason" not in state:
                # Sensitivity only. No premium decision or artificial fill during a gap.
                continue
            # Stop at the first gap, block the ticker for the day like an unpriced exit.
            state["unpriced"] = True
            break
        confirmed = at < _signal_deadline(s, close) - 3 * MIN and side * (
            b.close - s.reference
        ) >= 0.25 * abs(s.reference - s.stop)
        _observe(state, state, OptionQuote(code, px, px, at, *meta), confirmed, True)
        if "exit" in state:
            break
    return state


def cashflow(trade):
    p = trade["plan"]
    buys = [(p["qty"], trade["entry"])]
    sells = [(p["remaining"] + p["exit_qty"], trade["exit"])]
    for e in p["events"]:
        if e["qty"]:
            (buys if e["action"] == "ADD" else sells).append((e["qty"], e["price"]))
    assert sum(n for n, _ in buys) == sum(n for n, _ in sells)
    fees = sum(commission(n) for n, _ in buys + sells)
    cost, proceeds = [sum(n * 100 * Decimal(str(px)) for n, px in rows) for rows in (buys, sells)]
    gross = proceeds - cost
    net = gross - fees
    return {
        k: float(v)
        for k, v in dict(
            gross=gross,
            commission=fees,
            net=net,
            half=net - (cost + proceeds) * Decimal("0.005"),
            stress=net - (cost + proceeds) * Decimal("0.01"),
        ).items()
    }


def allowed(t, gate):
    early = (t.signal.ts.hour, t.signal.ts.minute) <= (10, 30)
    vol = t.rvol >= MIN_BREAKOUT_VOLUME
    return {
        "all": True,
        "early": early,
        "volume": vol,
        "either": early or vol,
        "both": early and vol,
    }[gate]


def evaluate(events, paths, gate, selection, policy, *, strict=True):
    books = defaultdict(list)
    out = []
    for t in events:
        s = t.signal
        book = books[s.ts.date(), t.symbol]
        if (
            not allowed(t, gate)
            or not eligible(book, s.ts)
            or sum(x["signal"]["direction"] == s.direction for x in book) >= 2
        ):
            continue
        choice, n = pick(t, paths, selection)
        if not choice:
            continue
        trade = replay(t, choice, policy, strict=strict)
        book.append(trade)
        item = dict(
            ts=s.ts.isoformat(),
            symbol=t.symbol,
            side=s.direction,
            code=choice[1],
            choices=n,
            rvol=round(t.rvol, 3),
            gate=gate,
            selection=selection,
            policy=policy,
            first=trade["entry"],
        )
        if "exit" in trade:
            item.update(
                reason=trade["reason"],
                exit_at=trade["exit_at"],
                last=trade["exit"],
                **cashflow(trade),
            )
        else:
            item["reason"] = "MISSING"
        out.append(item)
    return out


def summary(rows):
    ok = [x for x in rows if "net" in x]
    days = Counter()
    for row in ok:
        days[row["ts"][:10]] += row["net"]
    return dict(
        n=len(ok),
        missing=len(rows) - len(ok),
        multi=sum(x["choices"] > 1 for x in ok),
        wins=sum(x["gross"] > 0 for x in ok),
        netwins=sum(x["net"] > 0 for x in ok),
        **{
            k: round(sum(x[k] for x in ok), 2)
            for k in ("gross", "commission", "net", "half", "stress")
        },
        worst=round(min((r["net"] for r in ok), default=0), 2),
        ex_best_day=round(sum(days.values()) - max(days.values(), default=0), 2),
        days=len(days),
    )


def save(name, rows):
    with (DATA / name).open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(dict.fromkeys(k for row in rows for k in row)))
        w.writeheader()
        w.writerows(rows)


def report(plan, events, paths):
    details = []
    aggregates = []
    print("triggers", len(events), len(set(t.signal.ts.date() for t in events)), "sessions")
    for gate in ("all", "volume", "early", "either", "both"):
        for selection in ("old", "near", "cost"):
            for policy in EXITS:
                rows = evaluate(events, paths, gate, selection, policy)
                details.extend(rows)
                splits = dict(
                    full=rows,
                    early=[r for r in rows if r["ts"][:10] < str(CHECK)],
                    late=[r for r in rows if r["ts"][:10] >= str(CHECK)],
                )
                for part, sample in splits.items():
                    aggregates.append(
                        dict(
                            gate=gate,
                            selection=selection,
                            policy=policy,
                            part=part,
                            **summary(sample),
                        )
                    )
    for gate, selection in (("all", "old"), ("volume", "old"), ("volume", "cost")):
        for policy in EXITS:
            observed_only = evaluate(events, paths, gate, selection, policy, strict=False)
            aggregates.append(
                dict(
                    gate=gate,
                    selection=selection,
                    policy=policy,
                    part="skip_unobserved",
                    **summary(observed_only),
                )
            )
    matched = {
        policy: {
            (r["ts"], r["code"]): r
            for r in details
            if (r["gate"], r["selection"], r["policy"]) == ("volume", "cost", policy) and "net" in r
        }
        for policy in EXITS
    }
    common = set.intersection(*(set(x) for x in matched.values()))
    for policy, book in matched.items():
        aggregates.append(
            dict(
                gate="volume",
                selection="cost",
                policy=policy,
                part="matched",
                **summary([book[key] for key in sorted(common)]),
            )
        )
    save(f"{plan.family}-trades.csv", details)
    save(f"{plan.family}-report.csv", aggregates)


def main():
    if not (DATA / "quotes").is_dir():
        raise SystemExit("Expanded historical cache missing. Do not compare with published counts.")
    series, paths = load(), files()
    for plan in (TREND, ACTIVE):
        report(plan, triggers(series, plan), paths)


if __name__ == "__main__":
    main()
