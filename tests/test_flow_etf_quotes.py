"""Local-only OpenD book fixtures for the ETF confirmation reference."""

import json
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from app.integrations.flow_quotes import FlowQuotes, OptionQuote, PollQuotes
from app.services.flow_etf_quotes import follow_etf, screen_etf
from app.services.flow_plan import premium_targets
from app.services.flow_strategy import Signal
from app.services.trading_calendar import ET

pytestmark = pytest.mark.asyncio
NOW = datetime(2026, 12, 16, 10, 30, 8, tzinfo=ET)
CLOSE = NOW.replace(hour=16, minute=0, second=0)
TARGETS = premium_targets(Decimal("1000"))
SIGNAL = Signal("breakout", NOW.replace(second=0), "CALL", 640, 639, 641, 15, "")
BOOK = OptionQuote(
    "US.QQQ261217C640000",
    1.48,
    1.5,
    NOW,
    "QQQ",
    date(2026, 12, 17),
    640,
    "CALL",
    delta=0.45,
    theta=-0.5,
    received_at=NOW,
    bid_size=2,
    ask_size=2,
)


def _poll(*books):
    source = AsyncMock(spec=FlowQuotes)
    source.expirations.return_value = (BOOK.expiry,)
    source.quotes.return_value = {b.code: b for b in books}
    return PollQuotes(source)


async def test_reference_is_json_only_and_reuses_one_snapshot():
    feed = _poll(BOOK)
    result = await screen_etf(feed, TARGETS, "QQQ", SIGNAL, NOW, CLOSE)
    assert json.loads(json.dumps(result, allow_nan=False)) == {
        "code": BOOK.code,
        "contract": "QQQ 12/17 640C",
        "bid": 1.48,
        "ask": 1.5,
        "qty": 2,
        "timestamp": NOW.isoformat(),
        "received_at": NOW.isoformat(),
    }
    feed.source.quotes.assert_awaited_once()
    feed.source.select.assert_not_awaited()


async def test_put_reference_preserves_side_and_rounds_up():
    put = replace(
        BOOK, symbol="SPY", code="US.SPY261217P640000", side="PUT", delta=-0.4, ask=1.6, bid=1.58
    )
    signal = replace(SIGNAL, direction="PUT", target=639, stop=641)
    option = await screen_etf(_poll(put), TARGETS, "SPY", signal, NOW, CLOSE)
    assert option["contract"] == "SPY 12/17 640P"
    assert option["qty"] == 2


@pytest.mark.parametrize("missing", ["delta", "theta", "ask_size", "bid_size", "received_at"])
async def test_rechecks_other_books_if_top_pick_is_incomplete(missing):
    top = replace(BOOK, **{missing: None})
    next_best = replace(BOOK, code="US.QQQ261217C641000", strike=641, ask=2.45, bid=2.43)
    feed = _poll(top, next_best)
    result = await screen_etf(feed, TARGETS, "QQQ", SIGNAL, NOW, CLOSE)
    assert result["code"] == next_best.code
    feed.source.quotes.assert_awaited_once()


@pytest.mark.parametrize(
    "changes",
    [
        {"bid_size": 0},
        {"ask_size": 1},
        {"bid_size": 1},
        {"bid": 1.41},
        {"bid": 1.51},
        {"delta": -0.45},
        {"delta": 0.61},
        {"theta": 0.2},
        {"theta": -25},
        {"ask": 2.51, "bid": 2.50},
        {"timestamp": NOW - timedelta(seconds=9)},
        {"received_at": NOW + timedelta(seconds=18)},
        {"strike": 641},
        {"side": "PUT"},
        {"expiry": NOW.date()},
        {"delta": None},
        {"theta": None},
        {"received_at": None},
    ],
)
async def test_incomplete_stale_costly_or_unfillable_entries_are_omitted(changes):
    assert (
        await screen_etf(_poll(replace(BOOK, **changes)), TARGETS, "QQQ", SIGNAL, NOW, CLOSE)
        is None
    )


async def test_confirmation_time_direction_and_target_space_are_required():
    feed = _poll(BOOK)
    for signal in (replace(SIGNAL, ts=NOW - timedelta(minutes=1)), replace(SIGNAL, target=639)):
        assert await screen_etf(feed, TARGETS, "QQQ", signal, NOW, CLOSE) is None
    assert await screen_etf(feed, TARGETS, "GLD", SIGNAL, NOW, CLOSE) is None
    assert await screen_etf(feed, TARGETS, "QQQ", SIGNAL, NOW, NOW) is None
    feed.source.quotes.assert_not_awaited()
    small = replace(SIGNAL, target=640.1)
    assert await screen_etf(feed, TARGETS, "QQQ", small, NOW, CLOSE) is None


@pytest.mark.parametrize("minutes", [5, 15])
async def test_follow_checks_only_original_bid_and_allows_later_seconds(minutes):
    option = await screen_etf(_poll(BOOK), TARGETS, "QQQ", SIGNAL, NOW, CLOSE)
    now = NOW.replace(second=40) + timedelta(minutes=minutes)
    fresh = replace(BOOK, timestamp=now, received_at=now, bid=1.64, ask=1.85, delta=None)
    feed = _poll(fresh)
    assert await follow_etf(feed, option, now) == 1.64
    feed.source.quotes.assert_awaited_once_with([BOOK.code], now)
    feed.source.expirations.assert_not_awaited()
    for bad in (
        BOOK,
        replace(fresh, timestamp=now - timedelta(seconds=16)),
        replace(fresh, bid_size=0),
        replace(fresh, received_at=None),
        replace(fresh, code="US.QQQ261217C641000", strike=641),
        replace(fresh, side="PUT"),
    ):
        feed = _poll()
        feed.source.quotes.return_value = {BOOK.code: bad}
        assert await follow_etf(feed, option, now) is None
