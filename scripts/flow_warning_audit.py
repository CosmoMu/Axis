"""Passive timing studies from archived FLOW observations. No live quotes or execution."""

from __future__ import annotations

import argparse
import asyncio
import json
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

from app.config import Settings
from app.db.session import Database
from app.services.flow import MINUTE
from app.services.flow_entry_quality import FILTERS, quality
from app.services.flow_etf import WARNING_TIMING, _signal, confirmation, marker
from app.services.flow_portfolio import timestamp
from app.services.flow_strategy import _close, _sessions
from app.services.flow_universe import ACTIVE_ETFS
from app.services.trading_calendar import ET
from scripts.flow_equity_book_replay import entry, follow, read_polls
from scripts.flow_option_comparison import GUILD_ID, read_sessions


def _track(record, item, rows, i, signal, polls, quotes, close):
    at = rows[i].ts
    d = 1 if item["side"] == "CALL" else -1
    for lag in (5, 15):
        if i + lag < len(rows) and all(at + j * MINUTE in polls for j in range(1, lag + 1)):
            record[str(lag)] = d * (rows[i + lag].close / rows[i + 1].open - 1)
    book = entry(item["symbol"], signal, quotes, polls[at], close) if signal else None
    if not book:
        record["status"] = "no_snapshot"
    else:
        record.update(level=item["level"], rvol=item["rvol"])
        follow(record, signal, rows, i, book, quotes, polls, close)


def _prefix(day, records):
    # A later interruption must not erase an already observable warning.
    bars = list(records.values())
    rows = _sessions(bars, complete=False).get(day, [])
    if rows:
        return rows
    low, high = 0, len(bars)
    while high - low > 1:
        mid = (low + high) // 2
        prefix = _sessions(bars[:mid], complete=False).get(day, [])
        if prefix:
            rows, low = prefix, mid
        else:
            high = mid
    return rows


def observe(path, state):
    """Replay both clocks independently, even when the other clock failed or had no book."""
    day, bars, polls, quotes = read_polls(path, include_etfs=True)
    sessions = {}
    seen = set()
    for item in state.get("etf_watch", {}).get("events", []):
        if not item.get("live"):
            continue
        early = item.get("entry_timing") == WARNING_TIMING
        # New entries do not have a prerequisite yellow-card receipt. Include
        # every recorded trigger, including skipped/unpriced ones, exactly once.
        key = marker(item) if early else state.get("receipts", {}).get(marker(item))
        if (not early and (type(key) is not int or key <= 0)) or key in seen:
            continue
        seen.add(key)
        symbol, at = item["symbol"], timestamp(item["ts"])
        record = dict(symbol=symbol, warning=item["ts"], status="no_bar")
        if symbol not in sessions:
            sessions[symbol] = _prefix(day, bars.get(symbol, {}))
        rows = sessions[symbol]
        if early:
            record["confirmation_shadow"] = dict(record, decision=item["due"])
        ticks = polls.get(symbol, {})
        tick = ticks.get(at)
        i = next((k for k, bar in enumerate(rows) if bar.ts == at), None)
        if i is None or i < 21 or not tick or tick.second >= 26 or rows[i].close != item["price"]:
            yield record
            continue
        d = 1 if item["side"] == "CALL" else -1
        _track(record, item, rows, i, _signal(rows[: i + 1], d), ticks, quotes, _close(day))
        due = timestamp(item["due"])
        idx = i + (due - at) // MINUTE
        if due != at + (3 - (i + 1) % 3) * MINUTE or idx >= len(rows) or due not in ticks:
            yield record
            continue
        if early:
            control = record["confirmation_shadow"]
            if ticks[due].second < 26:
                signal = confirmation(item, rows[: idx + 1])
                if signal:
                    control["confirmed"] = True
                    _track(control, item, rows, idx, signal, ticks, quotes, _close(day))
                else:
                    control["status"] = "failed_confirmation"
        elif item.get("close") == rows[idx].close:
            record["quality"] = quality(item, rows[: idx + 1])
        yield record


def summarize(records, *, control=False):
    """The directional hit rate and post-fee option outcome have different denominators."""
    out = {}
    for group in (*ACTIVE_ETFS, "stocks", "all"):
        part = [
            r
            for r in records
            if group == "all"
            or group == r["symbol"]
            or (group == "stocks" and r["symbol"] not in ACTIVE_ETFS)
        ]
        priced = [r for r in part if r["status"] == "complete"]
        wins = sum(r["net"] > 0 for r in priced)
        out[group] = {
            "warnings": len(part),
            "missing_bar": sum(r["status"] == "no_bar" for r in part),
            "missing_snapshot": sum(r["status"] == "no_snapshot" for r in part),
            "path_gaps": sum(r["status"] == "path_gap" for r in part),
            "complete": len(priced),
            "wins": wins,
            "option_win_pct": round(100 * wins / len(priced), 2) if priced else None,
            "priced_net_usd": round(sum(r["net"] for r in priced), 2) if priced else None,
        }
        if control:
            out[group]["confirmed"] = sum(bool(r.get("confirmed")) for r in part)
            out[group]["failed_confirmation"] = sum(
                r["status"] == "failed_confirmation" for r in part
            )
        for lag in ("5", "15"):
            values = [r[lag] for r in part if lag in r]
            out[group][f"underlying_{lag}m"] = {
                "count": len(values),
                "favorable": sum(v > 0 for v in values),
                "flat": sum(v == 0 for v in values),
            }
    return out


def audit(runtime, sessions):
    records, missing = [], []
    features = defaultdict(dict)
    for day, state in sessions:
        if not state.get("etf_watch", {}).get("events"):
            continue
        path = runtime / "var" / "flow_journal" / f"{day}.jsonl"
        try:
            observed = list(observe(path, state))
        except (OSError, TypeError, KeyError, ValueError, ArithmeticError):
            missing.append(str(day))
            continue
        records.extend(observed)
        for r in observed:
            if r.get("quality"):
                features[day][r["symbol"], r["warning"]] = r["quality"]
    legacy = [r for r in records if "confirmation_shadow" not in r]
    early = [r for r in records if "confirmation_shadow" in r]
    return dict(
        groups=summarize(legacy),
        warning_v2=summarize(early),
        confirmation_shadow=summarize([r["confirmation_shadow"] for r in early], control=True),
        missing_days=missing,
        auto_switch=False,
    ), features


def filtered_pairs(days, ledgers, features):
    for key, label in FILTERS.items():
        pairs = []
        for (day, _), (live, _) in zip(days, ledgers, strict=True):
            ratings = [features.get(day, {}).get((t["symbol"], t.get("etf_trigger"))) for t in live]
            if any(r is None for r in ratings):
                # Keep the day in the coverage denominator but exclude both sides.
                pairs.append(None)
            else:
                pairs.append((live, [t for t, r in zip(live, ratings, strict=True) if r[key]]))
        yield label, pairs


async def run(runtime, days):
    settings = Settings.load(runtime)
    if settings.discord_guild_id != GUILD_ID or days < 1:
        raise ValueError("Wrong guild or window")
    db = Database(settings.require_database_url())
    today = datetime.now(ET).date()
    try:
        rows = await read_sessions(db, today - timedelta(days=days - 1), today)
    finally:
        await db.dispose()
    return audit(runtime, rows)[0]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--days", type=int, default=1)
    args = parser.parse_args()
    print(json.dumps(asyncio.run(run(args.runtime, args.days)), allow_nan=False))
