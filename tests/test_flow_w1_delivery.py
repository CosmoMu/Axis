"""Offline W1 integration from completed bars to private simulation cards."""

import json
from dataclasses import replace
from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from app.bot.flow_delivery import daily_card, option_room, trade_card
from app.integrations.flow_quotes import FlowQuotes, OptionQuote
from app.services.flow import advance
from app.services.flow_strategy import Bar
from app.services.trading_calendar import ET

MINUTE = timedelta(minutes=1)
STAMP = datetime(2026, 12, 7, 10, 40, tzinfo=ET)
NOW = STAMP.replace(second=8)
CLOSE = STAMP.replace(hour=16, minute=0)


def _breakout(side):
    bars = [Bar(STAMP - i * MINUTE, 100, 100.3, 99.7, 100, 1000) for i in range(69, 0, -1)]
    high, low, price = (100.8, 99.9, 100.7) if side == "CALL" else (100.1, 99.2, 99.3)
    return bars + [Bar(STAMP, 100, high, low, price, 1700)]


def _quote(symbol, side, bid=1.95):
    strike = 100 if symbol == "AMD" else 101 if side == "CALL" else 99
    code = f"US.{symbol}261211{side[0]}{strike}000"
    return OptionQuote(code, bid, 2.0, NOW, symbol, date(2026, 12, 11), strike, side)


@pytest.mark.asyncio
@pytest.mark.parametrize("side,label", [("CALL", "看多"), ("PUT", "看空")])
@pytest.mark.parametrize(
    "symbol,room", [("AMD", "flow_stock_options"), ("SPY", "flow_index_options")]
)
async def test_w1_option_and_etf_alert_through_missing_exit_quote(side, label, symbol, room):
    bars = _breakout(side)
    data = {symbol: bars, "GLD": bars}
    feed = AsyncMock(spec=FlowQuotes)
    quote = _quote(symbol, side)
    feed.select.side_effect = [quote, _quote("GLD", side, bid=1.5)]
    state = {}
    await advance(state, data, feed, NOW, CLOSE, weighted=True)
    assert state["rule"] == "W1/first/impulse/65/15"
    restarted = json.loads(json.dumps(state))
    await advance(restarted, data, feed, NOW.replace(second=16), CLOSE, weighted=True)
    assert restarted == state
    assert feed.select.await_count == 2
    option, proxy = restarted["trades"]
    assert option["entry"] == quote.ask and option["code"] == quote.code
    assert option_room(option["symbol"]) == room
    assert proxy["proxy"] and "价差" in proxy["route_reason"]
    assert option_room(proxy["symbol"]) == "flow_index_options"
    assert f"GLD → MGC / GC {label}" in trade_card(proxy).title
    for trade in (option, proxy):
        signal = trade["signal"]
        assert signal["strategy"] == "first" and signal["direction"] == side
        assert signal["max_minutes"] == 15
        assert "匹配 80/100（门槛 65）" in str(trade_card(trade).to_dict())

    price = bars[-1].close
    bars.extend(
        Bar(STAMP + i * MINUTE, price, price + 0.1, price - 0.1, price, 1000) for i in range(1, 15)
    )
    await advance(restarted, data, feed, NOW + 14 * MINUTE, CLOSE, weighted=True)
    feed.quotes.assert_not_awaited()
    assert all("reason" not in trade for trade in (option, proxy))
    deadline = STAMP + 15 * MINUTE
    bars.append(replace(bars[-1], ts=deadline))
    feed.quotes.return_value = {}
    await advance(restarted, data, feed, NOW + 15 * MINUTE, CLOSE, weighted=True)
    feed.quotes.assert_awaited_once_with([quote.code], NOW + 15 * MINUTE)
    assert proxy["reason"] == option["reason"] == "TIME"
    assert proxy["exit_at"] == option["trigger"] == deadline.isoformat()
    assert not {"code", "contract", "entry", "exit", "net"} & proxy.keys()
    assert not {"exit_at", "exit", "net"} & option.keys()
    assert "等待有效买价" in trade_card(option, closed=True).description

    state = json.loads(json.dumps(restarted))
    retry = deadline.replace(second=40)
    feed.quotes.return_value = {quote.code: replace(quote, timestamp=retry, bid=2.5, ask=2.55)}
    await advance(state, {}, feed, retry, CLOSE, weighted=True)
    settled = json.loads(json.dumps(state))
    await advance(state, {}, feed, retry, CLOSE, weighted=True)
    assert settled == state and feed.quotes.await_count == 2
    option, proxy = state["trades"]
    assert option["exit_at"] == retry.isoformat() and option["trigger"] == deadline.isoformat()
    assert option["exit"] == 2.5 and option["net"] == 48
    assert "+25.00%" in trade_card(option, closed=True).description
    assert "盈亏" not in str(trade_card(proxy, closed=True).to_dict())
    daily = daily_card(
        STAMP.date(), dict(state, observed=3, expected=389, receipts={"entry0": 42, "entry1": 43})
    )
    assert "已计 1 笔" in daily.description and "+25.00%" in daily.fields[0].value
    assert "ETF 方向观察 · 1 次" in daily.fields[-1].name


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "symbol,quote",
    [
        ("SPY", None),
        ("SPY", _quote("SPY", "PUT", bid=0)),
        ("SPY", _quote("SPY", "CALL")),
        ("SPY", replace(_quote("SPY", "PUT"), timestamp=NOW - MINUTE)),
        ("AMD", _quote("AMD", "PUT", bid=1.5)),
    ],
)
async def test_w1_rejected_quote_cannot_become_an_alert_or_backfill(symbol, quote):
    feed = AsyncMock(spec=FlowQuotes)
    feed.select.return_value = quote
    state, data = {}, {symbol: _breakout("PUT")}
    await advance(state, data, feed, NOW, CLOSE, weighted=True)
    state = json.loads(json.dumps(state))
    feed.select.return_value = _quote(symbol, "PUT")
    await advance(state, data, feed, NOW.replace(second=17), CLOSE, weighted=True)
    feed.select.assert_awaited_once_with(symbol, "PUT", 99.3, NOW)
    feed.quotes.assert_not_awaited()
    assert state["skipped"] == 1 and not state["trades"]


@pytest.mark.asyncio
async def test_w1_ignores_a_second_breakout_even_if_first_quote_was_unavailable():
    feed = AsyncMock(spec=FlowQuotes)
    feed.select.return_value = None
    bars = _breakout("CALL")
    state = {}
    await advance(state, {"SPY": bars}, feed, NOW, CLOSE, weighted=True)
    bars.extend(Bar(STAMP + i * MINUTE, 100, 100.3, 99.7, 100, 1000) for i in range(1, 5))
    bars.append(Bar(STAMP + 5 * MINUTE, 100, 101.5, 99.9, 101.4, 1700))
    later = NOW + 5 * MINUTE
    feed.select.return_value = replace(_quote("SPY", "CALL"), timestamp=later)
    await advance(state, {"SPY": bars}, feed, later, CLOSE, weighted=True)
    feed.select.assert_awaited_once_with("SPY", "CALL", 100.7, NOW)
    assert not state["trades"] and state["skipped"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("high,volume,score", [(100.8, 1000, 65), (101.4, 1700, 60)])
async def test_w1_checks_impulse_cutoff_before_requesting_a_quote(high, volume, score):
    # Strong close contributes 15 points. Extra volume alone contributes only 10.
    bars = _breakout("CALL")
    bars[-1] = replace(bars[-1], low=99.8, high=high, volume=volume)
    feed = AsyncMock(spec=FlowQuotes)
    feed.select.return_value = _quote("AMD", "CALL")
    state = {}
    await advance(state, {"AMD": bars}, feed, NOW, CLOSE, weighted=True)
    if score == 65:
        feed.select.assert_awaited_once_with("AMD", "CALL", 100.7, NOW)
        [trade] = state["trades"]
        assert "匹配 65/100" in trade["signal"]["reason"]
    else:
        feed.select.assert_not_awaited()
        assert state["trades"] == []
