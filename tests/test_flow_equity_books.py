"""Offline tests for the session universe, price screen and recorded path replay."""

import json
from dataclasses import replace
from datetime import timedelta
from time import monotonic
from unittest.mock import AsyncMock

import pytest

from app.bot.cogs.flow import FlowCog
from app.integrations.flow_quotes import PollQuotes
from app.services.flow_etf import advance_etf, confirmation, marker, warning
from app.services.flow_etf_quotes import pick_etf
from app.services.flow_journal import FlowJournal
from app.services.flow_plan import premium_targets
from app.services.flow_universe import live_symbols, session_symbols
from scripts.flow_equity_book_replay import report
from tests.test_flow_etf_routing import CLOSE, EXPIRY, OPEN, bars, snapshot


@pytest.mark.asyncio
async def test_filtered_daily_scope_and_retired_retests():
    source = AsyncMock()
    state = {"retests": [{"status": "armed", "symbol": "NVDA"}]}
    cog = FlowCog(None, None, {}, source, trend_enabled=True, etf_enabled=True)
    with session_symbols(["ANT", "ANT", "SPXW", "GLD", "ES", "GOOG"]):
        names = live_symbols()
        assert len(names) == 13 and "ANT" in names
        inputs = {key: bars(70) for key in (*names, "GLD", "SPXW", "ES", "GOOG", "ZZZ")}
        await cog._advance_plans(state, inputs, snapshot(70).timestamp, CLOSE)
    assert [r["status"] for r in state["retests"]] == ["expired"]
    assert {e["symbol"] for e in state["etf_watch"]["events"]} == set(names)
    assert "ANT" not in live_symbols()
    assert not state["trades"] and not state["trend"]["trades"]
    source.expirations.assert_not_awaited()
    source.quotes.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "missing", ["receipt", "theta", "delta", "bid_size", "ask_size", "timeout"]
)
async def test_stock_confirmation_requires_receipt_and_complete_market_data(missing):
    state = {"trend": {"trades": [], "delivery": "channels"}, "receipts": {}}
    source = AsyncMock()
    source.expirations.return_value = (EXPIRY,)
    for n in (70, 72):
        q = snapshot(n, "NVDA")
        if n == 72 and missing != "receipt":
            state["receipts"][marker(state["etf_watch"]["events"][0])] = 1
            if missing != "timeout":
                source.quotes.return_value = {q.code: replace(q, **{missing: None})}
        await advance_etf(
            state,
            {"NVDA": bars(n)},
            PollQuotes(source),
            premium_targets(),
            q.timestamp,
            CLOSE,
            live=True,
            started=monotonic() - 9 if missing == "timeout" else None,
        )
    assert not state["trend"]["trades"]
    assert state["etf_watch"]["events"][0]["status"] == (
        "expired" if missing in {"receipt", "timeout"} else "unpriced"
    )
    assert source.quotes.await_count == int(missing not in {"receipt", "timeout"})


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["complete", "gap", "late", "backfill", "first_rejected"])
async def test_multi_observations_are_offline_replayable_without_backfill(tmp_path, scenario):
    journal = FlowJournal(tmp_path)
    source = AsyncMock()
    source.journal = journal
    source.expirations.return_value = (EXPIRY,)
    item = warning("NVDA", bars(70), CLOSE, equity=True)
    signal = confirmation(item, bars(72))
    assert signal and not confirmation(item, bars(71)) and not confirmation(item, bars(73))
    try:
        for n in range(72 if scenario == "backfill" else 70, 75):
            book = snapshot(n, "NVDA")
            now = book.timestamp
            journal.bars(now, {"NVDA": bars(n)})
            if n == 72:
                if scenario == "late":
                    now = now.replace(second=26)
                    book = replace(book, timestamp=now, received_at=now)
                if scenario == "first_rejected":
                    journal.multi(now, "NVDA", signal, [replace(book, delta=None)], None)
                    now += timedelta(seconds=2)
                    book = replace(book, timestamp=now, received_at=now)
                source.quotes.return_value = {book.code: book}
                pick = await pick_etf(
                    PollQuotes(source), premium_targets(), "NVDA", signal, now, CLOSE
                )
                assert (pick is None) == (scenario == "late")
                if scenario == "late":
                    journal.sample(now, [book.code], [book])
            elif n > 72 and not (n == 73 and scenario == "gap"):
                journal.sample(now, [book.code], [book])
    finally:
        journal._writer.shutdown(wait=True)
    path = tmp_path / f"{OPEN.date()}.jsonl"
    data = [json.loads(line) for line in path.read_text().splitlines()]
    assert not any(row["kind"] == "candidate" for row in data)
    result = report([path])
    if scenario == "complete":
        assert any(row["kind"] == "multi" and row["selected"] == book.code for row in data)
        assert result["counts"] == {"complete": 1}
        assert result["win_pct"] == 0
        assert result["entries"][0]["entry"] == 1.5 and result["entries"][0]["exit"] == 0.9
    else:
        assert result["priced_net_usd"] is result["win_pct"] is None
        if scenario == "backfill":
            assert not result["warnings"]
        else:
            assert result["counts"] == {
                "path_gap" if scenario == "gap" else "no_eligible_snapshot": 1
            }
