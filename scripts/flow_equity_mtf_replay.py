"""Offline equity breakout replay on archived OpenD option prints. No broker or network I/O.

OpenD labels bars by their end. At confirmation t we observe the first prints
of [t, t+1), lock one contract, then price it in [t+1, t+2). The extra minute
prevents asynchronous prints used for ranking from also setting the fill.
All times in the ledger denote interval starts, not exact execution times.
"""

from __future__ import annotations

# ruff: noqa: E402
import argparse
import hashlib
import json
import sys
from collections import Counter
from dataclasses import replace
from datetime import date, datetime
from math import fsum
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.integrations.flow_quotes import OptionQuote, _parse_contract, entry_codes, entry_rank
from app.services import flow_etf
from app.services.flow import MINUTE, _due, _observe, _signal_deadline, budget_trade
from app.services.flow_portfolio import commission_breakdown
from app.services.flow_strategy import Bar, Signal, _close, exit_check
from app.services.flow_universe import ACTIVE_ETFS, coverage_symbols, valid_root
from scripts.flow_entry_replay import END, TARGETS, files
from scripts.flow_weighted_backtest import DATA, load

START = date(2026, 11, 6)
# Historical membership only. Never backfill the latest hot list into past sessions.
STOCKS = tuple(s for s in coverage_symbols(END) if s not in ACTIVE_ETFS and valid_root(s))


def archive(*, include_etfs=False):
    paths = files()
    for path in (DATA / "single/prints").glob("US.*-????-??-??.json"):
        if path.name in paths:
            raise ValueError(f"Duplicate contract-day {path.name}")
        paths[path.name] = path
    tape = {}
    dates = set()
    digest = hashlib.sha256()
    for name, path in sorted(paths.items()):
        day = date.fromisoformat(path.stem[-10:])
        meta = _parse_contract(path.stem[:-11], day)
        if not meta or not START <= day <= END:
            continue
        if meta[0] not in STOCKS and (
            not include_etfs or meta[0] not in ACTIVE_ETFS or meta[1].weekday() != 4
        ):
            continue
        if meta[1].weekday() != 4:
            raise ValueError("Expected next-Friday option archive")
        raw = path.read_bytes()
        digest.update(name.encode() + hashlib.sha256(raw).digest())
        tape[name] = json.loads(raw)
        if not isinstance(tape[name], dict):
            raise ValueError(f"Invalid option archive {name}")
        if tape[name]:
            dates.add(day)
    if not dates:
        raise ValueError("Missing local equity option prints")
    return tape, dict(
        contract_days=len(tape),
        empty=sum(not v for v in tape.values()),
        dates=len(dates),
        sha256=digest.hexdigest(),
    )


def first_print(prices: dict, minute: datetime) -> float | None:
    # Scalar archives already exclude zero-volume bars. OHLCV rows use open only.
    value = prices.get((minute + MINUTE).strftime("%Y-%m-%d %H:%M:%S"))
    if isinstance(value, list):
        if len(value) != 5 or type(value[4]) not in (int, float) or not 0 < value[4] < float("inf"):
            return None
        value = value[0]
    return value if type(value) in (int, float) and 0 < value < float("inf") else None


def _rank(signal, strike, price):
    return entry_rank(
        signal.reference, strike, price, TARGETS.entry, TARGETS.entry_limit, total=TARGETS.total
    )


def select(item: dict, signal: Signal, tape: dict, *, prior_minute=False) -> OptionQuote | None:
    day = signal.ts.date()
    options = []
    status = "no_contract_day"
    for code in entry_codes(item["symbol"], signal.direction, signal.reference, day):
        prices = tape.get(f"{code}-{day}.json")
        if prices is None:
            continue
        if status == "no_contract_day":
            status = "no_selection_print"
        price = first_print(prices, signal.ts - MINUTE if prior_minute else signal.ts)
        if price is None:
            continue
        status = "outside_budget"
        meta = _parse_contract(code, day)
        rank = _rank(signal, meta[2], price)
        if rank is not None:
            options.append((rank, code, price, meta))
    if not options:
        item.update(status=status)
        return None
    _, code, price, meta = min(options)
    item.update(code=code, choices=len(options), selection_price=price)
    # A print is a single mark. No spread, size, Greeks or sub-minute ticks are inferred.
    return OptionQuote(code, price, price, signal.ts, *meta)


def follow(item, signal, rows, index, quote, prices, close):
    trade = budget_trade(signal, quote, TARGETS, rows[: index + 1], item["rvol"], None)
    trade["breakout_level"] = item["level"]
    plan = trade["plan"]
    item.update(
        entry_at=trade["entry_at"], entry=trade["entry"], qty=plan["qty"], events=plan["events"]
    )
    side = 1 if signal.direction == "CALL" else -1
    deadline = _signal_deadline(signal, close) - 3 * MINUTE
    for j in range(index + 1, len(rows)):
        bar = rows[j]
        recent = rows[j - 1 : j + 1]
        # The last two completed bars suffice for runner reversal; no future OHLC.
        due = _due(trade, signal, recent, bar.ts, close, True, None)
        px = first_print(prices, bar.ts)
        if not due or px is None:
            item.update(
                status="path_gap", missing_at=bar.ts.isoformat(), reason=trade.get("reason")
            )
            trade["unpriced"] = True
            return trade
        confirmed = bar.ts < deadline and side * (bar.close - signal.reference) >= 0.25 * abs(
            signal.reference - signal.stop
        )
        mark = replace(quote, timestamp=bar.ts, bid=px, ask=px)
        _observe(trade, trade, mark, confirmed, True, recent=recent)
        if "exit" in trade:
            item.update(
                status="complete",
                exit_at=trade["exit_at"],
                exit=trade["exit"],
                reason=trade["reason"],
                **commission_breakdown(trade),
            )
            return trade
    raise ValueError("Session ended before mandatory close")


def replay(
    symbol: str,
    rows: list[Bar],
    tape: dict,
    *,
    delay: bool = True,
    include_etfs: bool = False,
    decision=None,
    prior_minute=False,
) -> list[dict]:
    """Process one validated, contiguous RTH session from the hashed stock archive."""
    if delay and prior_minute:
        raise ValueError("Use either a prior-minute contract lock or a delayed entry, not both")
    if (symbol in ACTIVE_ETFS and not include_etfs) or not valid_root(symbol):
        return []
    day = rows[0].ts.date()
    close = _close(day)
    state = {"trend": {"trades": []}}
    events = []
    available = rows[0].ts
    for i, bar in enumerate(rows):
        if len(events) == 3:
            break
        if bar.ts < available:
            continue
        item = flow_etf.warning(symbol, rows[: i + 1], close, equity=True)
        if not item or not flow_etf._allowed(state, symbol, item["side"], bar.ts):
            continue
        events.append(item)
        available = bar.ts + 15 * MINUTE
        due = datetime.fromisoformat(item["due"])
        index = i + (due - bar.ts) // MINUTE
        if decision is None:
            signal = flow_etf.confirmation(item, rows[: index + 1])
        else:
            index, signal = decision(item, rows, i, index)
            if signal is not None:
                item["decision_at"] = signal.ts.isoformat()
        if signal is None:
            item.update(status="failed_confirmation")
            continue
        quote = select(item, signal, tape, prior_minute=prior_minute)
        if not quote:
            continue
        prices = tape[f"{quote.code}-{day}.json"]
        if delay or prior_minute:
            index += int(delay)
            at = rows[index].ts
            if delay and exit_check(signal, rows[index]):
                item.update(status="invalid_before_entry")
                continue
            price = first_print(prices, at)
            if price is None:
                item.update(status="no_entry_print")
                continue
            if _rank(signal, quote.strike, price) is None:
                item.update(status="entry_outside_budget")
                continue
            quote = replace(quote, timestamp=at, bid=price, ask=price)
        trade = follow(item, signal, rows, index, quote, prices, close)
        if trade.get("unpriced"):
            break
        # Live eligibility uses the option's entry/exit comparison and exit-based cooldown.
        # Keep the fee-adjusted research result on the event, never on this live-style trade.
        available = max(available, datetime.fromisoformat(trade["exit_at"]))
        state["trend"]["trades"].append(trade)
    return events


def _percent(n, total):
    return round(100 * n / total, 2) if total else None


def summary(events):
    counts = Counter(item["status"] for item in events)
    confirmed = len(events) - counts["failed_confirmation"]
    complete = [item for item in events if item["status"] == "complete"]
    n = len(complete)
    return dict(
        warnings=len(events),
        confirmed=confirmed,
        entered=n + counts["path_gap"],
        complete=n,
        coverage_pct=_percent(n, confirmed),
        priced_days=len({item["due"][:10] for item in complete}),
        skipped={k: v for k, v in sorted(counts.items()) if k != "complete"},
        **{
            metric: dict(
                wins=(wins := sum(item[metric] > 0 for item in complete)),
                win_pct=_percent(wins, n),
                usd=round(fsum(item[metric] for item in complete), 2) if n else None,
            )
            for metric in ("gross", "net", "stress")
        },
    )


def run(*, ledger=False):
    tape, info = archive()
    series = load()
    sessions = [
        (symbol, rows)
        for symbol in STOCKS
        for rows in series[symbol]
        if START <= rows[0].ts.date() <= END
    ]
    report = dict(
        start=str(START),
        end=str(END),
        sessions=len({rows[0].ts.date() for _, rows in sessions}),
        stocks=STOCKS,
        archive=info,
        method=(
            "Equity MTF, 3 warnings/day, live cooldown and risk30 dynamic exits from confirmation. "
            "Rank next-Friday contracts on first post-confirmation minute opens. Main result locks "
            "the code before entering on the following minute open. Same-open sensitivity assumes "
            "simultaneous prints. Stop at first missing minute and block that stock for the day. "
            "$1,000 reference per signal, independent budgets. USD gross, net after estimated "
            "commission and SEC fees, stress deducts another 1% per side. Only complete trades "
            "enter win rates. Coverage = complete / confirmed. Nonrandom, incomplete archives. "
            "No hot-list backfill, spreads, depth, Greeks, intraminute sampling or actual fills."
        ),
    )
    for key, delay in (("locked", True), ("same_open_sensitivity", False)):
        events = [
            event for symbol, rows in sessions for event in replay(symbol, rows, tape, delay=delay)
        ]
        events.sort(key=lambda e: (e["ts"], e["symbol"]))
        report[key] = dict(
            overall=summary(events),
            by_symbol={s: summary([e for e in events if e["symbol"] == s]) for s in STOCKS},
        )
        if ledger:
            report[key]["events"] = events
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger", action="store_true", help="Include all warnings and trades")
    print(json.dumps(run(ledger=parser.parse_args().ledger), indent=2, allow_nan=False))
