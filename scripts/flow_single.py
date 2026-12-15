"""One virtual account for both FLOW families. Offline. No order or Discord client."""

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
    entry_rank,
)
from app.services.flow_composite import score_composite  # noqa: E402
from app.services.flow_portfolio import (  # noqa: E402
    PROFILES,
    REGULAR,
    SMALL,
    Ticket,
    account,
    daily,
    stats,
    write_csv,
)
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


def historical(*, regular=False, series=None):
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
    targets = REGULAR if regular else SMALL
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
                        rank = entry_rank(
                            s.reference,
                            meta[2],
                            price,
                            targets.entry,
                            targets.entry_limit,
                            total=targets.total if regular else None,
                        )
                        if rank is None:
                            continue
                        if not regular:
                            rank = abs(meta[2] - s.reference) / s.reference
                        picks.append((rank, code, price, path, meta))
                    if not picks:
                        audit["outside_budget" if priced else "no_print"] += 1
                        continue
                    rank, code, price, path, meta = min(picks)
                    used.add(path)
                    audit["affordable"] += 1
                    # Select first. Do not inspect later liquidity when choosing the strike.
                    quotes = {}
                    for j in range(1, s.max_minutes + 6):
                        tick = s.ts + MIN * j
                        px = _opening(path, tick)
                        if px is not None:
                            quotes[tick] = OptionQuote(
                                code, px, px, tick + timedelta(seconds=30), *meta
                            )
                    pool[d][s.ts].append(
                        Ticket(sym, s, code, price, rvol, rank, scores.components, timeline, quotes)
                    )
    audit["contract_days"] = len(used)
    return pool, dict(audit)


def backtest():
    DATA.mkdir(parents=True, exist_ok=True)
    summary = []
    series = replay.load()
    for regular in (False, True):
        pool, audit = historical(regular=regular, series=series)
        tag = "original" if regular else "small"
        print(tag, len(pool), audit)
        (DATA / f"{tag}-coverage.json").write_text(json.dumps(audit))
        for scope, period in [
            ("all", pool),
            ("common", {k: v for k, v in pool.items() if k >= replay.START}),
        ]:
            for name in PROFILES:
                for mode, strict, lag in (
                    ("strict", True, 0),
                    ("sparse", False, 0),
                    ("delayed", False, 5),
                ):
                    rows = account(period, name, regular=regular, strict=strict, delay=lag)
                    info = stats(rows)
                    summary.append(dict(budget=tag, sample=scope, mode=mode, profile=name, **info))
                    if scope == "all" and name in ("composite", "technical"):
                        prefix = tag if name == "composite" else tag + "-technical"
                        if name == "composite":
                            print(mode, info)
                        write_csv(DATA / (prefix + "-" + mode + ".csv"), rows)
    write_csv(DATA / "comparison.csv", summary)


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
