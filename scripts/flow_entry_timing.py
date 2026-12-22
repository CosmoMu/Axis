"""Compare timing on the same local bar and option archives. No credentials or network."""

from __future__ import annotations

import json
from collections import defaultdict
from decimal import Decimal
from functools import partial
from statistics import fmean

from app.domain.personal_execution import FlowSizeMode
from app.services import flow_etf
from app.services.flow_entry_quality import FILTERS, quality
from app.services.flow_execution import _take_profit_quantity
from app.services.flow_portfolio import commission_breakdown
from app.services.flow_strategy import _close
from app.services.flow_universe import ACTIVE_ETFS
from scripts import flow_equity_mtf_replay as history

POLICIES = ("current", "early", "aligned", *FILTERS)


def size_200(event):
    """Replay signal actions with the fixed personal tier, without repricing the signal."""
    size = FlowSizeMode.USD_200
    equity = Decimal(1000)
    if event["status"] not in {"complete", "path_gap"}:
        return None
    price = Decimal(str(event["entry"]))
    initial = size.entry_quantity(price, equity)
    if not initial:
        return None
    if event["status"] == "path_gap":
        return dict(event, qty=initial, events=[])
    remaining = initial
    actions = []
    added = False
    for child in event["events"]:
        action = child["action"]
        if action == "ADD":
            px = Decimal(str(child["price"]))
            if added or px <= price:
                continue
            qty = size.add_quantity(px, equity, equity, initial)
            remaining += qty
            added = True
        elif action in {"TP1", "TP2"}:
            qty = _take_profit_quantity(action, remaining, event["events"])
            remaining -= qty
        else:
            raise ValueError("Unknown action")
        actions.append(dict(child, qty=qty, remaining=remaining))
    plan = dict(qty=initial, remaining=remaining, exit_qty=0, events=actions)
    result = commission_breakdown(dict(entry=event["entry"], exit=event["exit"], plan=plan))
    return {**event, **result, "qty": initial, "events": actions}


def stats(events):
    completed = [e for e in events if e["status"] == "complete"]
    total = len(completed)
    wins = sum(e["net"] > 0 for e in completed)
    net = sum(e["net"] for e in completed)
    return {
        "complete": total,
        "gaps": sum(e["status"] == "path_gap" for e in events),
        "wins": wins,
        "win_pct": round(wins * 100 / total, 2) if total else None,
        "net_usd": round(net, 2) if total else None,
        "net_without_best": round(net - max(e["net"] for e in completed), 2) if total > 1 else None,
        "stress_usd": round(sum(e["stress"] for e in completed), 2) if total else None,
    }


def single_slot(events, *, stop_after_two=False):
    """At a tie use ETF scan order then a fixed symbol order, never eventual returns."""
    order = ("QQQ", "SPY", *history.STOCKS)
    occupied = {}
    losses = defaultdict(int)
    selected = []
    for item in sorted(events, key=lambda e: (e["entry_at"], order.index(e["symbol"]))):
        at = item["entry_at"]
        day = at[:10]
        if at <= occupied.get(day, "") or losses[day] >= 2:
            continue
        selected.append(item)
        # A missing exit freezes the remaining session. No same-minute reuse.
        occupied[day] = item["exit_at"] if item["status"] == "complete" else day + "T23:59:59"
        if stop_after_two and item["status"] == "complete":
            # All of these paths are intraday. No other entry can precede this exit.
            assert item["exit_at"][:10] == day
            losses[day] = losses[day] + 1 if item["net"] < 0 else 0
    return selected


def decision(item, rows, i, due, *, policy):
    # The early alternative must include alerts that ultimately fail confirmation.
    if policy == "early" or (policy == "aligned" and (i + 1) % 3 == 0):
        return i, flow_etf._signal(rows[: i + 1], 1 if item["side"] == "CALL" else -1)
    if policy not in ("current", "aligned", *FILTERS):
        raise ValueError("Unknown timing rule")
    prefix = rows[: due + 1]
    signal = flow_etf.confirmation(item, prefix)
    if signal and policy in FILTERS:
        metrics = quality(item, prefix)
        if not metrics or not metrics[policy]:
            return due, None
    return due, signal


def options(series, *, clock="delayed", policies=POLICIES, ledger=False):
    if clock not in {"prior", "delayed", "same_print"}:
        raise ValueError("Unknown archive clock")
    tape, source = history.archive(include_etfs=True)
    result = {}
    candidates = defaultdict(list)
    for label, symbols in (("ETF", ACTIVE_ETFS), ("stocks", history.STOCKS)):
        result[label] = {}
        for policy in policies:
            rule = partial(decision, policy=policy)
            events = [
                event
                for symbol in symbols
                for rows in series[symbol]
                if history.START <= rows[0].ts.date() <= history.END
                for event in history.replay(
                    symbol,
                    rows,
                    tape,
                    include_etfs=True,
                    decision=rule,
                    delay=clock == "delayed",
                    prior_minute=clock == "prior",
                )
            ]
            summary = history.summary(events)
            settled = [e for e in events if e["status"] == "complete"]
            pnl = [e["net"] for e in settled]
            sized = [row for event in events if (row := size_200(event))]
            candidates[policy].extend(sized)
            result[label][policy] = {
                "usd200": {
                    "group": stats(sized),
                    **{
                        symbol: stats([e for e in sized if e["symbol"] == symbol])
                        for symbol in symbols
                    },
                },
                "warnings": summary["warnings"],
                "entries": summary["entered"],
                "complete": summary["complete"],
                "days": summary["priced_days"],
                "net": summary["net"],
                "stress": summary["stress"]["usd"],
                "without_best": round(sum(pnl) - max(pnl), 2) if len(pnl) > 1 else None,
                "per_symbol": {
                    symbol: stats([e for e in events if e["symbol"] == symbol])
                    for symbol in symbols
                },
            }
    slots = {}
    for policy, events in candidates.items():
        selected = single_slot(events)
        capped = single_slot(events, stop_after_two=True)
        slots[policy] = dict(
            pooled=stats(events),
            single=stats(selected),
            two_loss_limit=stats(capped),
            blocked_after_two=len(selected) - len(capped),
            skipped=len(events) - len(selected),
            etfs=stats([e for e in selected if e["symbol"] in ACTIVE_ETFS]),
            stocks=stats([e for e in selected if e["symbol"] not in ACTIVE_ETFS]),
            by_symbol={
                sym: stats([e for e in selected if e["symbol"] == sym])
                for sym in (*ACTIVE_ETFS, *history.STOCKS)
            },
        )
        if ledger:
            slots[policy]["ledger"] = selected
            slots[policy]["protected_ledger"] = capped
    return dict(clock=clock, source=source, results=result, usd200=slots)


def underlying(series):
    # Same warning pool for all rules. Diagnostic only, with no simulated portfolio.
    # One bar after the decision for entry, 5/15 completed minutes from entry for markout.
    out = defaultdict(list)
    for symbol in (*ACTIVE_ETFS, *history.STOCKS):
        group = "ETF" if symbol in ACTIVE_ETFS else "stocks"
        for number, rows in enumerate(series[symbol]):
            split = "first170" if number < 170 else "last60"
            close = _close(rows[0].ts.date())
            allowed = rows[0].ts
            warnings = 0
            for i, bar in enumerate(rows):
                if bar.ts < allowed or warnings >= 3:
                    continue
                item = flow_etf.warning(symbol, rows[: i + 1], close, equity=True)
                if not item:
                    continue
                warnings += 1
                allowed = bar.ts + 15 * history.MINUTE
                due = i + 3 - (i + 1) % 3
                if due + 15 >= len(rows):
                    continue
                for policy in POLICIES:
                    index, signal = decision(item, rows, i, due, policy=policy)
                    if not signal:
                        continue
                    entry = rows[index + 1].open
                    side = 1 if item["side"] == "CALL" else -1
                    changes = [
                        side * (rows[index + lag].close / entry - 1) * 10000 for lag in (5, 15)
                    ]
                    out[f"{group}/{split}/{policy}"].append(changes)
    return {
        name: dict(
            n=len(changes),
            bps_5m=round(fmean(c[0] for c in changes), 3),
            bps_15m=round(fmean(c[1] for c in changes), 3),
            favorable_15m_pct=round(100 * fmean(c[1] > 0 for c in changes), 2),
        )
        for name, changes in sorted(out.items())
    }


if __name__ == "__main__":
    data = history.load()
    for key in ("prior", "same_print"):
        print(
            json.dumps(options(data, clock=key, policies=("current", "early")), allow_nan=False),
            flush=True,
        )
    print(json.dumps(options(data), allow_nan=False), flush=True)
    print(json.dumps(underlying(data), allow_nan=False))
