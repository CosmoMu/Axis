"""Both production plans observe option books without synthesizing executions."""

import json
from dataclasses import replace
from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from app.integrations.flow_quotes import FlowQuotes, OptionQuote
from app.services.flow import advance, eligible, option_hurdle
from app.services.flow_strategy import Bar, Signal
from app.services.flow_weighted import ACTIVE, TREND
from app.services.trading_calendar import ET

MINUTE = timedelta(minutes=1)
STAMP = datetime(2026, 12, 15, 10, 40, tzinfo=ET)
NOW = STAMP.replace(second=8)
CLOSE = STAMP.replace(hour=16, minute=0)
BOOK = OptionQuote("US.SPY261218C101000", 1.95, 2, NOW, "SPY", date(2026, 12, 18), 101, "CALL")


def _breakout():
    rows = [Bar(STAMP - i * MINUTE, 100, 100.3, 99.7, 100, 1000) for i in range(69, 0, -1)]
    return {"SPY": rows + [Bar(STAMP, 100, 100.8, 99.9, 100.7, 1700)]}


async def _poll(plan, state, feed, now=NOW):
    bars = _breakout() if now < STAMP + MINUTE else {}
    await advance(state, bars, feed, now, CLOSE, weighted=True, plan=plan, quotes_only=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("plan", [ACTIVE, TREND])
async def test_records_only_observed_books_and_retries_exit_in_same_minute(plan):
    state, feed = {}, AsyncMock(spec=FlowQuotes)
    feed.select.return_value = BOOK
    await _poll(plan, state, feed)
    state = json.loads(json.dumps(state))
    await _poll(plan, state, feed, NOW.replace(second=14))
    feed.select.assert_awaited_once_with("SPY", "CALL", 100.7, NOW)
    [item] = state["trades"]
    assert state["rule"] == plan.key and item["code"] == BOOK.code
    assert (item["entry_bid"], item["entry"], item["entry_at"]) == (1.95, 2, NOW.isoformat())
    end = NOW + item["signal"]["max_minutes"] * MINUTE
    feed.quotes.return_value = {}
    await _poll(plan, state, feed, end)
    assert item["reason"] == "TIME" and "exit" not in item
    retry = end.replace(second=43)
    feed.quotes.return_value = {BOOK.code: replace(BOOK, timestamp=retry, bid=2.5, ask=2.8)}
    await _poll(plan, state, feed, retry)
    assert (item["exit"], item["exit_ask"], item["exit_at"]) == (2.5, 2.8, retry.isoformat())
    assert not {"net", "shares", "quantity", "fees", "commission", "proxy"} & item.keys()
    assert eligible([item], retry + 15 * MINUTE)


@pytest.mark.asyncio
@pytest.mark.parametrize("plan", [ACTIVE, TREND])
@pytest.mark.parametrize(
    "quote",
    [
        None,
        replace(BOOK, code="US.SPY261218C102000"),
        replace(BOOK, symbol="QQQ"),
        replace(BOOK, strike=102),
        replace(BOOK, timestamp=STAMP - timedelta(seconds=1)),
        replace(BOOK, received_at=NOW + timedelta(seconds=16)),
        replace(BOOK, timestamp=NOW + timedelta(seconds=1)),
        replace(BOOK, bid=0),
        replace(BOOK, ask=float("nan")),
        replace(BOOK, bid=1.2),
        replace(BOOK, delta=0.001, theta=-1),
    ],
)
async def test_no_invalid_entry_or_etf_fallback(plan, quote):
    state, feed = {}, AsyncMock(spec=FlowQuotes)
    feed.select.return_value = quote
    await _poll(plan, state, feed)
    feed.select.return_value = BOOK
    await _poll(plan, state, feed, NOW.replace(second=16))
    assert state["trades"] == [] and state["skipped"] == 1
    assert feed.select.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("plan", [ACTIVE, TREND])
@pytest.mark.parametrize("change", [{"side": "PUT"}, {"code": "US.SPY261218C102000"}, {"bid": 0}])
async def test_exit_never_uses_bad_book_or_later_minute_after_restart(plan, change):
    state, feed = {}, AsyncMock(spec=FlowQuotes)
    feed.select.return_value = BOOK
    await _poll(plan, state, feed)
    end = NOW + state["trades"][0]["signal"]["max_minutes"] * MINUTE
    feed.quotes.return_value = {BOOK.code: replace(BOOK, timestamp=end, **change)}
    await _poll(plan, state, feed, end)
    feed.quotes.return_value = {BOOK.code: replace(BOOK, timestamp=end)}
    await _poll(plan, state, feed, end.replace(second=24))
    state = json.loads(json.dumps(state))
    feed.quotes.return_value = {BOOK.code: replace(BOOK, timestamp=end + MINUTE)}
    await _poll(plan, state, feed, end + MINUTE)
    [item] = state["trades"]
    assert item["unpriced"] and not {"exit", "exit_at", "exit_ask", "net"} & item.keys()
    assert feed.quotes.await_count == 2
    assert not eligible([item], end + 30 * MINUTE)


def test_quote_hurdle_preserves_spread_and_decay_but_removes_assumed_fee():
    signal = Signal("first", STAMP, "CALL", 100, 99, 100.12, 15, "")
    quote = replace(BOOK, delta=0.5, theta=0)
    assert "手续费" in option_hurdle(signal, quote)
    assert option_hurdle(signal, quote, quotes_only=True) is None
    reason = option_hurdle(signal, replace(quote, bid=1.94), quotes_only=True)
    assert "价差" in reason and "手续费" not in reason
    assert "时间损耗" in option_hurdle(signal, replace(quote, theta=-1), quotes_only=True)


def test_eligibility_uses_bid_vs_ask_preserving_historical_net_and_cooldown():
    down = {"entry": 2, "exit": 1.99, "exit_at": NOW.isoformat()}
    flat = {**down, "exit": 2}
    historical = {**down, "exit": 2.01, "net": -1}
    boundary = NOW + 15 * MINUTE
    assert not eligible([down], boundary - timedelta(seconds=1))
    assert eligible([down, flat], boundary)
    assert not eligible([down, down], boundary)
    assert not eligible([historical, down], boundary)
    assert not eligible([{**down, "exit": None}], boundary)
