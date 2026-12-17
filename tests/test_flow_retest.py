"""Graded entries consume only the observed prefix, including after a restart."""

import json
from dataclasses import replace
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from app.integrations.flow_quotes import FlowQuotes, PollQuotes
from app.services import flow_retest as gate
from app.services.flow import advance, finish
from app.services.flow_journal import FlowJournal
from app.services.flow_plan import premium_targets
from app.services.flow_strategy import Bar
from app.services.flow_weighted import ACTIVE, TREND, detect_scored
from app.services.trading_calendar import ET

AT = datetime(2026, 12, 17, 10, 40, tzinfo=ET)
CLOSE = AT.replace(hour=16, minute=0)
M = timedelta(minutes=1)


def history(up=True):
    rows = [Bar(AT - i * M, 100, 100.3, 99.7, 100, 1000) for i in range(69, 0, -1)]
    rows.append(Bar(AT, 100, 101, 99.9, 100.7, 1700) if up else Bar(AT, 100, 100.1, 99, 99.3, 1700))
    return rows


def observe(rows, score=65, plan=TREND):
    signal, actual = detect_scored(rows, plan)
    assert actual == 65
    book = {"trades": []}
    gate.start(book, "AAPL", rows, signal, score, 1.7, CLOSE)
    return book, book["retests"][0]


def follow(rows, item, opening, high, low, close, volume=800):
    rows.append(Bar(rows[-1].ts + M, opening, high, low, close, volume))
    return gate.check(item, rows, rows[-1].ts)


@pytest.mark.parametrize("up", [True, False])
@pytest.mark.parametrize("score", [65, 74, 75, 84])
def test_boundary_scores_and_direction_are_symmetric(up, score):
    rows = history(up)
    _, item = observe(rows, score)
    candle = (100.55, 100.69, 100.25, 100.6) if up else (99.45, 99.75, 99.31, 99.4)
    signal = follow(rows, item, *candle)
    if score < 75:
        assert signal is None and item["status"] == "armed"
        item = json.loads(json.dumps(item))
        # Intrabar spike, but the close is exactly on the pivot.
        touch = (100.6, 101, 100.5, 100.69) if up else (99.4, 99.5, 99, 99.31)
        assert follow(rows, item, *touch) is None
        signal = follow(rows, item, *touch[:3], 100.7 if up else 99.3)
    assert signal.ts == rows[-1].ts and signal.reference == rows[-1].close
    assert signal.stop == item["stop"] and signal.target == item["target"]
    assert item["status"] == "unpriced" and signal.max_minutes == 15


def test_failed_retest_cancels_and_a_later_rally_cannot_revive_it():
    rows = history()
    _, item = observe(rows)
    assert follow(rows, item, 100.6, 100.72, 100.52, 100.68) is None  # no touch
    assert follow(rows, item, 100.6, 100.7, 100.1, 100.2) is None
    assert follow(rows, item, 100.2, 100.4, 100, 100.15) is None
    assert item["status"] == "failed"
    assert follow(rows, item, 100.15, 101, 100.1, 100.95) is None


def test_volume_shape_engulf_and_reset():
    rows = history()
    _, item = observe(rows)
    follow(rows, item, 100.55, 100.69, 100.25, 100.6, 1700)
    assert item["status"] == "waiting"  # equal volume
    follow(rows, item, 100.6, 100.61, 100.29, 100.31)
    assert item["status"] == "waiting"  # short wick
    follow(rows, item, 100.3, 100.7, 100.29, 100.65)
    assert item["status"] == "armed" and item["pivot"] == 100.7  # engulfing body
    follow(rows, item, 100.6, 100.6, 100, 100.2)
    assert item["status"] == "waiting" and "pivot" not in item
    assert follow(rows, item, 100.4, 101, 100.4, 100.9) is None
    assert item["status"] == "expired"


@pytest.mark.parametrize("mode", ["missing", "late", "gap", "stop", "target", "finish"])
def test_stale_or_invalid_setup_is_never_backfilled(mode):
    rows = history()
    book, item = observe(rows)
    if mode == "missing":
        assert gate.pending(book, AT + M, {})
        assert not gate.pending(book, AT + M + timedelta(seconds=21), {})
    elif mode == "late":
        assert not gate.pending(book, AT + M + timedelta(seconds=26), {"AAPL": []})
    elif mode == "finish":
        finish(book)
    else:
        if mode == "gap":
            del rows[20]
        high = item["target"] if mode == "target" else 100.7
        low = item["stop"] if mode == "stop" else 100.25
        assert follow(rows, item, 100.55, high, low, 100.6) is None
    assert item["status"] == ("invalid" if mode in ("stop", "target") else "expired")
    assert book["trades"] == []


def test_original_boundary_is_specific_to_each_strategy():
    rows = history()
    rows[0] = replace(rows[0], high=100.5)
    assert observe(rows, plan=ACTIVE)[1]["level"] == 100.5
    assert observe(rows)[1]["level"] == 100.3


@pytest.mark.asyncio
async def test_confirmation_rejects_missing_book_and_logs_trigger_score(tmp_path):
    rows = history()
    feed = AsyncMock(spec=FlowQuotes)
    feed.journal = FlowJournal(tmp_path)
    feed.quotes.return_value = {}
    state = {}
    try:
        for step in range(3):
            if step == 1:
                rows.append(Bar(AT + M, 100.55, 100.69, 100.25, 100.6, 500))
            if step == 2:
                rows.append(Bar(AT + 2 * M, 100.6, 101, 100.5, 100.74, 900))
            poll = PollQuotes(feed)
            poll.select_budget = AsyncMock(return_value=None)
            await advance(
                state,
                {"AAPL": rows},
                poll,
                AT + step * M + timedelta(seconds=8),
                CLOSE,
                weighted=True,
                quotes_only=True,
                budgeted=True,
                plan=TREND,
                targets=premium_targets(),
            )
            assert poll.select_budget.await_count == int(step == 2)
            assert state["trades"] == []
    finally:
        feed.journal._writer.shutdown()
    assert state["retests"][0]["status"] == "unpriced"
    data = (tmp_path / "2026-12-17.jsonl").read_text().splitlines()
    [record] = [row for row in map(json.loads, data) if row["kind"] == "candidate"]
    assert record["technical"] == 65 and record["rvol"] == 1.7
    assert record["breakout_at"] == AT.isoformat()
    assert record["signal"]["ts"] == (AT + 2 * M).isoformat()
