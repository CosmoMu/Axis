"""Owner trend paper fills use exact option books and never underlying returns."""

import json
from dataclasses import replace
from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from app.integrations.flow_quotes import FlowQuotes, OptionQuote
from app.services.flow import advance, finish
from app.services.flow_shadow import observe
from app.services.flow_strategy import Bar
from app.services.flow_weighted import ACTIVE, TREND, detect_weighted
from app.services.trading_calendar import ET

MINUTE = timedelta(minutes=1)
STAMP = datetime(2026, 12, 15, 10, 40, tzinfo=ET)
NOW = STAMP.replace(second=8)
CLOSE = STAMP.replace(hour=16, minute=0)
EXPIRY = date(2026, 12, 18)


def _bars(side="CALL"):
    rows = [Bar(STAMP - i * MINUTE, 100, 100.3, 99.7, 100, 1000) for i in range(69, 0, -1)]
    # Inside the opening range, but outside the previous twenty minutes.
    rows[0] = replace(rows[0], high=102, low=98)
    bounds = (100.8, 99.9, 100.7) if side == "CALL" else (100.1, 99.2, 99.3)
    return rows + [Bar(STAMP, 100, *bounds, 1700)]


def _book(symbol="AMD", side="CALL", at=NOW):
    strike = 100 if symbol == "AMD" else 101 if side == "CALL" else 99
    code = f"US.{symbol}261218{side[0]}{strike}000"
    return OptionQuote(code, 1.95, 2, at, symbol, EXPIRY, strike, side)


async def _advance(state, feed, data, now=NOW):
    await advance(state, data, feed, now, CLOSE, weighted=True, plan=TREND)


@pytest.mark.asyncio
@pytest.mark.parametrize("symbol,side", [("AMD", "CALL"), ("SPY", "PUT")])
async def test_trend_matches_shadow_and_prices_only_the_option(symbol, side):
    data = {symbol: _bars(side)}
    baseline, state, shadow = {}, {}, {}
    feed = AsyncMock(spec=FlowQuotes)
    await advance(baseline, data, feed, NOW, CLOSE, weighted=True)
    assert baseline["rule"] == ACTIVE.key and not baseline["trades"]
    feed.select.assert_not_awaited()
    observe(shadow, data, NOW, CLOSE)
    expected = next(t for t in shadow["shadow"]["trades"] if t["plan"] == TREND.key)
    quote = _book(symbol, side, NOW + timedelta(seconds=1))
    feed.select.return_value = replace(quote, received_at=NOW + timedelta(seconds=3))
    await _advance(state, feed, data)
    state = json.loads(json.dumps(state))
    await _advance(state, feed, data, NOW.replace(second=16))
    assert state["rule"] == TREND.key == "W1/trend/impulse/65/15"
    feed.select.assert_awaited_once_with(symbol, side, expected["reference"], NOW)
    [trade] = state["trades"]
    assert trade["entry"] == quote.ask and trade["code"] == quote.code
    for key in ("reference", "stop", "target", "ts"):
        assert trade["signal"][key] == expected[key]
    assert trade["signal"]["max_minutes"] == expected["hold"] == 15
    assert not trade.get("proxy")
    deadline = NOW + 15 * MINUTE
    feed.quotes.return_value = {}
    await _advance(state, feed, {}, deadline)
    assert trade["reason"] == "TIME" and "net" not in trade
    retry = deadline.replace(second=43)
    feed.quotes.return_value = {quote.code: replace(quote, timestamp=retry, bid=2.5, ask=2.8)}
    await _advance(state, feed, {}, retry)
    await _advance(state, feed, {}, retry)
    assert feed.quotes.await_count == 2
    assert trade["exit"] == 2.5 and trade["net"] == 48
    assert trade["exit_at"] == retry.isoformat()
    assert trade["trigger"] == (STAMP + 15 * MINUTE).isoformat()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        dict(code="US.SPY261218C102000"),
        dict(symbol="QQQ"),
        dict(side="PUT"),
        dict(expiry=date(2026, 12, 25)),
        dict(strike=102),
        dict(bid=0),
        dict(bid=2.1),
        dict(ask=float("nan")),
        dict(bid=1.25),
        dict(delta=0.001, theta=-1),
        dict(timestamp=STAMP - timedelta(seconds=1)),
        dict(timestamp=NOW + timedelta(seconds=1)),
        dict(timestamp=STAMP, received_at=STAMP.replace(second=16)),
        dict(timestamp=STAMP.replace(second=24), received_at=STAMP.replace(second=26)),
    ],
)
async def test_bad_etf_option_never_produces_direction_proxy_or_backfill(change):
    state, feed = {}, AsyncMock(spec=FlowQuotes)
    quote = _book("SPY")
    feed.select.return_value = replace(quote, **change)
    await _advance(state, feed, {"SPY": _bars()})
    feed.select.return_value = quote
    await _advance(state, feed, {"SPY": _bars()}, NOW.replace(second=16))
    assert feed.select.await_count == 1
    assert state["trades"] == [] and state["skipped"] == 1 and state["skip_reasons"]


@pytest.mark.asyncio
async def test_uses_shadow_cost_filter_for_etfs_and_rejects_mixed_ledgers():
    tiny = [
        replace(
            b, **{k: 100 + (getattr(b, k) - 100) * 0.01 for k in ("open", "high", "low", "close")}
        )
        for b in _bars()
    ]
    assert detect_weighted(tiny, TREND, require_equity_cost=False)
    assert detect_weighted(tiny, TREND) is None
    feed = AsyncMock(spec=FlowQuotes)
    await _advance({}, feed, {"SPY": tiny})
    with pytest.raises(ValueError):
        await _advance({"rule": ACTIVE.key}, feed, {"SPY": _bars()})
    feed.select.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        dict(code="US.AMD261218P100000"),
        dict(strike=103),
        dict(bid=0),
        dict(bid=2.1),
        dict(timestamp=NOW),
        dict(timestamp=STAMP + MINUTE, received_at=STAMP.replace(second=19) + MINUTE),
        dict(received_at=STAMP + 2 * MINUTE),
    ],
)
async def test_reject_invalid_exits_and_never_assign_a_later_bid_to_an_earlier_exit(change):
    feed = AsyncMock(spec=FlowQuotes)
    book = feed.select.return_value = _book()
    state = {}
    await _advance(state, feed, {"AMD": _bars()})
    hit = Bar(STAMP + MINUTE, 100, 110, 95, 108, 1000)
    now = NOW + MINUTE
    bad = replace(replace(book, timestamp=now), **change)
    feed.quotes.return_value = {book.code: bad}
    await _advance(state, feed, {"AMD": [*_bars(), hit]}, now)
    [trade] = state["trades"]
    assert trade["reason"] == "SL" and "net" not in trade
    state = json.loads(json.dumps(state))
    feed.quotes.return_value = {book.code: replace(book, timestamp=now + MINUTE)}
    await _advance(state, feed, {}, now + MINUTE)
    [trade] = state["trades"]
    assert trade["unpriced"] and "exit_at" not in trade and "net" not in trade
    feed.quotes.assert_awaited_once_with([book.code], now)
    finish(state)
    assert trade["unpriced"] and trade["reason"] == "SL"


@pytest.mark.asyncio
async def test_late_restart_cannot_shift_the_timeout_to_the_restart_minute():
    feed = AsyncMock(spec=FlowQuotes)
    feed.select.return_value = _book()
    state = {}
    await _advance(state, feed, {"AMD": _bars()})
    await _advance(state, feed, {}, NOW + 45 * MINUTE)
    [trade] = state["trades"]
    assert trade["unpriced"] and trade["trigger"] == (STAMP + 15 * MINUTE).isoformat()
    feed.quotes.assert_not_awaited()
