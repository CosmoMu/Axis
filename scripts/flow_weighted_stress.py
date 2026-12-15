"""Offline W1 replay through the live decision and card functions, with injected data faults.

Synthetic books are never used as historical performance evidence. No network, trading
account, Discord client, guild configuration, production state or credentials required.
"""

from __future__ import annotations

# ruff: noqa: E402
import asyncio
import csv
import json
import sys
from collections import Counter
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.bot.flow_delivery import trade_card
from app.integrations.flow_quotes import ETF_FUTURES
from app.services.flow import advance
from app.services.flow_weighted import ACTIVE
from scripts.flow_weighted_backtest import DEST, load
from scripts.flow_weighted_preview import FixedBook


class Book(FixedBook):
    def __init__(self, mode):
        self.mode = mode
        self.calls = 0

    async def select(self, *args):
        self.calls += 1
        quote = await super().select(*args)
        if self.mode == "missing":
            return None
        if self.mode == "wide":
            return replace(quote, bid=1.5)
        return quote


async def validate(trade, rows, mode):
    symbol = trade["symbol"]
    feed = Book(mode)
    i, j = int(trade["index"]), int(trade["end"])
    now = rows[i].ts.replace(second=26 if mode == "late" else 8)
    assert rows[i].ts.isoformat() == trade["ts"]
    close = rows[-1].ts
    prefix = rows[: i + 1]
    if mode == "gap":
        prefix = prefix[:7] + prefix[8:]
    state = {}
    await advance(state, {symbol: prefix}, feed, now, close, weighted=True)
    assert state["rule"] == ACTIVE.key
    if mode in ("late", "gap"):
        assert feed.calls == 0 and not state["trades"]
        return "blocked"
    # The same minute after a restart must have no new effect.
    restored = json.loads(json.dumps(state))
    await advance(restored, {symbol: prefix}, feed, now, close, weighted=True)
    assert feed.calls == 1 and state == restored
    if mode == "missing" or (mode == "wide" and symbol not in ETF_FUTURES):
        assert not state["trades"] and state["skipped"] == 1
        return "blocked"
    [item] = restored["trades"]
    assert item["signal"]["direction"] == trade["side"]
    assert f"匹配 {trade['score']}/100" in trade_card(item, demo=True).description
    assert bool(item.get("proxy")) == (mode == "wide")
    # Replay all newly completed minutes in one restart catch-up.
    await advance(
        restored, {symbol: rows[: j + 1]}, feed, rows[j].ts.replace(second=8), close, weighted=True
    )
    assert len(restored["trades"]) == 1 and item["reason"] == trade["reason"]
    assert "exit_at" in item and "模拟离场" in trade_card(item, closed=True, demo=True).title
    if mode == "wide":
        assert "net" not in item
        return "proxy"
    assert item["net"] == -3
    return "option"


async def run():
    if not __debug__:
        raise RuntimeError("Requires assertions")
    expected = json.loads((DEST / "selection.json").read_text())
    assert expected["selected"] == ACTIVE.key
    series = load()
    with (DEST / "selected.csv").open(encoding="utf-8-sig") as fp:
        trades = list(csv.DictReader(fp))
    assert len(trades) == expected["prefix_checks"]
    summary = {}
    for mode in ("normal", "gap", "late", "missing", "wide"):
        counts = Counter()
        for trade in trades:
            result = await validate(trade, series[trade["symbol"]][int(trade["day"])], mode)
            counts[result] += 1
        summary[mode] = dict(counts)
    report = {
        "strategy": ACTIVE.key,
        "cases": len(trades) * len(summary),
        "synthetic_books": True,
        "results": summary,
    }
    (DEST / "w1-stress.json").write_text(json.dumps(report, indent=2))
    print(report)


if __name__ == "__main__":
    asyncio.run(run())
