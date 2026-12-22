"""Read-only equity 5/3/1 replay from time-stamped FLOW journals, never the broker.

Only replay decisions once recorded bars were observable. Test the first archived
same-side snapshot, never the best poll of the minute. Require the original
contract every following minute and process intervening intra-minute quotes.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from app.services.flow import MINUTE, _book_ok, _due, _observe, _signal_deadline, budget_trade
from app.services.flow_etf import _allowed, confirmation, warning
from app.services.flow_etf_quotes import rank_snapshot
from app.services.flow_plan import premium_targets
from app.services.flow_portfolio import commission_breakdown, decode_bars, decode_book, timestamp
from app.services.flow_strategy import _close, _sessions
from app.services.flow_universe import ACTIVE_ETFS, valid_root

TARGETS = premium_targets(Decimal(1000))


def read_polls(path, *, include_etfs=False):
    day = date.fromisoformat(path.stem)
    bars, polls = defaultdict(dict), defaultdict(dict)
    quotes = defaultdict(lambda: defaultdict(dict))
    for line in path.read_text(encoding="utf-8").splitlines():
        raw = json.loads(line)
        at = timestamp(raw["at"])
        if at.date() != day or raw["version"] != 1:
            raise ValueError("Wrong session or journal version")
        minute = at.replace(second=0, microsecond=0)
        if raw["kind"] == "bars":
            for symbol, chunk in raw["series"].items():
                if (symbol in ACTIVE_ETFS and not include_etfs) or not valid_root(symbol):
                    continue
                if "universe" in raw and symbol not in raw["universe"]:
                    continue
                for bar in decode_bars(chunk):
                    if bar.ts.date() == day and bar.ts <= minute:
                        bars[symbol].setdefault(bar.ts, bar)
                        # Bootstrap bars can inform subsequent signals only.
                        if bar.ts == minute:
                            polls[symbol].setdefault(minute, at)
        elif raw["kind"] in ("multi", "candidate", "held", "sample"):
            for book in raw["books"]:
                q = decode_book(book)
                if (q.symbol in ACTIVE_ETFS and not include_etfs) or not q.received_at:
                    continue
                quotes[q.symbol, minute][at].setdefault(q.code, q)
    return day, bars, polls, quotes


def entry(symbol, signal, quotes, poll, close):
    for at, batch in sorted(quotes.get((symbol, signal.ts), {}).items()):
        if at < poll or at.second >= 26:
            continue
        side = [q for q in batch.values() if q.side == signal.direction]
        if side:
            return rank_snapshot(side, TARGETS, symbol, signal, at, close)
    return None


def follow(event, signal, rows, index, book, quotes, polls, close):
    symbol = event["symbol"]
    trade = budget_trade(signal, book, TARGETS, rows[: index + 1], event["rvol"], None)
    trade["breakout_level"] = event["level"]
    event.update(contract=book.code, entry=book.ask, qty=trade["plan"]["qty"])
    d = 1 if signal.direction == "CALL" else -1
    last = book.timestamp
    for j in range(index, len(rows)):
        bar = rows[j]
        seen = False
        if bar.ts not in polls:
            break
        recent = rows[max(index, j - 1) : j + 1]
        for at, batch in sorted(quotes.get((symbol, bar.ts), {}).items()):
            q = batch.get(book.code)
            if not q or q.timestamp <= last or at < polls[bar.ts]:
                continue
            if not _book_ok(q, symbol, signal, at, close, exiting=True, budgeted=True):
                continue
            if (q.bid_size or 0) < trade["plan"]["remaining"]:
                continue
            if not _due(trade, signal, recent, bar.ts, close, True, None, poll_second=at.second):
                break
            last, seen = q.timestamp, True
            confirmed = (
                bar.ts > signal.ts
                and at < _signal_deadline(signal, close) - 3 * MINUTE
                and d * (bar.close - signal.reference) >= 0.25 * abs(signal.reference - signal.stop)
            )
            _observe(trade, trade, q, confirmed, True, recent=recent)
            if "exit" in trade:
                event.update(
                    status="complete",
                    reason=trade["reason"],
                    exit_at=trade["exit_at"],
                    exit=trade["exit"],
                    **commission_breakdown(trade),
                )
                return trade
        if j > index and not seen:
            break
    event.update(status="path_gap", missing_at=bar.ts.isoformat())
    return None


def replay(path):
    day, bars, polls, quotes = read_polls(path)
    close = _close(day)
    events = []
    for symbol, records in sorted(bars.items()):
        rows = _sessions(list(records.values()), complete=False).get(day, [])
        history = []
        state = {"trend": {"trades": []}}
        for i, bar in enumerate(rows):
            poll = polls[symbol].get(bar.ts)
            if not poll or poll.second >= 26:
                continue
            if len(history) >= 3:
                break
            if history and bar.ts < history[-1] + 15 * MINUTE:
                continue
            event = warning(symbol, rows[: i + 1], close, equity=True)
            if not event or not _allowed(state, symbol, event["side"], bar.ts):
                continue
            events.append(event)
            history.append(bar.ts)
            due = datetime.fromisoformat(event["due"])
            index = i + (due - bar.ts) // MINUTE
            poll = polls[symbol].get(due)
            if not poll or poll.second >= 26:
                event["status"] = "missing_confirmation"
                continue
            signal = confirmation(event, rows[: index + 1])
            if not signal:
                event["status"] = "failed_confirmation"
                continue
            book = entry(symbol, signal, quotes, poll, close)
            if not book:
                event["status"] = "no_eligible_snapshot"
                continue
            trade = follow(event, signal, rows, index, book, quotes, polls[symbol], close)
            if not trade:
                break
            state["trend"]["trades"].append(trade)
    return events


def report(paths):
    events = [event for path in paths for event in replay(path)]
    counts = Counter(e["status"] for e in events)
    settled = [e["net"] for e in events if e["status"] == "complete"]
    wins = sum(n > 0 for n in settled)
    return dict(
        sessions=[p.stem for p in paths],
        warnings=len(events),
        counts=counts,
        wins=wins,
        win_pct=round(100 * wins / len(settled), 2) if settled else None,
        priced_net_usd=round(sum(settled), 2) if settled else None,
        entries=[e for e in events if "contract" in e],
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("journals", type=Path, nargs="+")
    args = parser.parse_args()
    print(json.dumps(report(sorted(set(args.journals))), indent=2, allow_nan=False))
