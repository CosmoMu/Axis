"""Offline five-minute diagnostics of FLOW watch alerts on locked minute histories.

The combined feed is filtered once, then grouped by kind. Dollar figures are
independent share proxies, not portfolio or option returns. No tuning or orders.
"""

from __future__ import annotations

# ruff: noqa: E402
import csv
import json
import sys
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from statistics import fmean, quantiles

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.services.flow_strategy import FEE_PER_SIDE, NOTIONAL, SLIPPAGE_BPS, Bar, _cost
from app.services.flow_watch import LIFETIME, WatchEvent, choose, watch_candidates, window
from scripts.flow_weighted_backtest import INTERVALS, load

DEST = ROOT / "var/flow/scalp-20261214"
KINDS = ("OR5", "OR15", "R20")
WINDOWS = ("morning", "midday", "late")
HORIZON = LIFETIME
STRESS_BPS = 2.0


@dataclass(frozen=True)
class Observation:
    day: str
    ts: str
    symbol: str
    index: int
    kind: str
    side: str
    level: float
    price: float
    strength: int
    am: bool
    window: str
    next_open: float | None = None
    close_5m: float | None = None
    outside_5m: bool | None = None
    inside_any: bool | None = None
    on_or_inside_any: bool | None = None
    signed_bps: float | None = None
    shares: int | None = None
    net: float | None = None
    stress: float | None = None


def accept(session: dict[str, list[Bar]]) -> list[WatchEvent]:
    """Resolve same-minute competition and daily limits before measuring outcomes."""
    batches = defaultdict(list)
    for symbol, bars in session.items():
        for event in watch_candidates(symbol, bars):
            if event.symbol != symbol or event.ts != bars[event.index].ts:
                raise ValueError("Watch event does not match source bar")
            batches[event.ts].append(event)
    history = []
    for ts in sorted(batches):
        history.extend(choose(batches[ts], history))
    return history


def observe(event: WatchEvent, bars: list[Bar]) -> Observation:
    start = event.index + 1
    future = bars[start : start + HORIZON]
    attrs = dict(
        day=event.ts.date().isoformat(),
        ts=event.ts.isoformat(),
        symbol=event.symbol,
        index=event.index,
        kind=event.kind,
        side=event.side,
        level=event.level,
        price=event.price,
        strength=event.strength,
        am=event.ts.hour < 12,
        window=WINDOWS[window(event.ts)],
    )
    if len(future) < HORIZON:
        return Observation(**attrs)
    sign = {"CALL": 1, "PUT": -1}[event.side]
    distances = [sign * (bar.close - event.level) for bar in future]
    entry, exit_price = future[0].open, future[-1].close
    shares = int(NOTIONAL / entry)
    move = sign * (exit_price - entry)
    net = shares * move - _cost(shares, entry, exit_price)
    extra_cost = (STRESS_BPS - SLIPPAGE_BPS) * shares * (entry + exit_price) / 10_000
    return Observation(
        **attrs,
        next_open=entry,
        close_5m=exit_price,
        outside_5m=distances[-1] > 0,
        inside_any=min(distances) < 0,
        on_or_inside_any=min(distances) <= 0,
        signed_bps=10_000 * move / entry,
        shares=shares,
        net=net,
        stress=net - extra_cost,
    )


def distribution(values):
    if not values:
        return None
    percentiles = (10, 25, 50, 75, 90, 95)
    if len(values) == 1:
        return {f"p{i}": round(values[0], 3) for i in percentiles}
    cuts = quantiles(values, n=100, method="inclusive")
    return {f"p{i}": round(cuts[i - 1], 3) for i in percentiles}


def metrics(days: list[str], alerts: list[Observation]):
    counts = Counter(a.day for a in alerts)
    daily = [counts[d] for d in days]
    complete = [a for a in alerts if a.close_5m is not None]
    moves = [a.signed_bps for a in complete]
    net = sum(a.net for a in complete)
    stress = sum(a.stress for a in complete)

    def pct(values):
        return round(100 * fmean(values), 2) if values else None

    return dict(
        sessions=len(days),
        active_days=len(counts),
        alerts=len(alerts),
        alerts_per_day=round(fmean(daily), 3),
        daily_quantiles=distribution(daily),
        daily_max=max(daily),
        am_pct=pct([a.am for a in alerts]),
        window_counts={w: sum(a.window == w for a in alerts) for w in WINDOWS},
        window_pct={w: pct([a.window == w for a in alerts]) for w in WINDOWS},
        complete=len(complete),
        missing_5m=len(alerts) - len(complete),
        outside_5m_pct=pct([a.outside_5m for a in complete]),
        inside_any_pct=pct([a.inside_any for a in complete]),
        on_or_inside_any_pct=pct([a.on_or_inside_any for a in complete]),
        mean_signed_bps=round(fmean(moves), 3) if moves else None,
        signed_bps_quantiles=distribution(moves),
        net=round(net, 2),
        net_mean=round(net / len(complete), 3) if complete else None,
        stress=round(stress, 2),
        stress_mean=round(stress / len(complete), 3) if complete else None,
    )


def replay(series):
    days, ledger = [], []
    for sessions in zip(*series.values(), strict=True):
        session = dict(zip(series, sessions, strict=True))
        (day,) = {bars[0].ts.date().isoformat() for bars in sessions}
        days.append(day)
        for event in accept(session):
            bars = session[event.symbol]
            prefix = bars[: event.index + 1]
            if list(watch_candidates(event.symbol, prefix, latest=True)) != [event]:
                raise ValueError(f"Event not reproduced on prefix: {event.symbol} {event.ts}")
            ledger.append(observe(event, bars))

    periods = {}
    for name in ("full", "train", "check"):
        start, end = INTERVALS[name]
        interval = days[start:end]
        rows = [a for a in ledger if interval[0] <= a.day <= interval[-1]]
        periods[name] = dict(
            start=interval[0],
            end=interval[-1],
            combined=metrics(interval, rows),
            **{k: metrics(interval, [a for a in rows if a.kind == k]) for k in KINDS},
        )
    summary = dict(
        symbols=list(series),
        prefix_checks=len(ledger),
        horizon_minutes=HORIZON,
        notional_usd=NOTIONAL,
        fee_per_side_usd=FEE_PER_SIDE,
        slippage_per_side_bps=SLIPPAGE_BPS,
        stress_per_side_bps=STRESS_BPS,
        method=(
            "One shared alert history per day. Daily counts include zero days. AM is before "
            "12:00 ET. Morning through 11:30 ET, midday 11:31-13:29 ET, late from 13:30 ET. "
            "Only complete same-session windows enter outcomes. Outside requires a "
            "close strictly beyond the level at +5. Inside means any of the next five closes "
            "strictly back across the level. Both can occur. Signed moves use next open to +5 "
            "close. USD sums are independent whole-share proxies, not option or portfolio P&L."
        ),
        periods=periods,
    )
    DEST.mkdir(parents=True, exist_ok=True)
    with (DEST / "alerts.csv").open("w", newline="", encoding="utf-8") as fp:
        writer = csv.DictWriter(fp, fieldnames=[f.name for f in fields(Observation)])
        writer.writeheader()
        writer.writerows(asdict(a) for a in ledger)
    (DEST / "summary.json").write_text(json.dumps(summary, indent=2, allow_nan=False) + "\n")
    print("sample kind alerts/day alerts outside5% inside_any% mean_bps mean_net mean_stress")
    for name, period in periods.items():
        for kind in ("combined", *KINDS):
            row = period[kind]
            print(
                name,
                kind,
                row["alerts_per_day"],
                row["alerts"],
                row["outside_5m_pct"],
                row["inside_any_pct"],
                row["mean_signed_bps"],
                row["net_mean"],
                row["stress_mean"],
            )
        print(name, period["combined"]["window_counts"])


if __name__ == "__main__":
    replay(load())
