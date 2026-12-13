from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from app.integrations.flow_quotes import FlowQuotes, OptionQuote
from app.services.flow import advance, eligible, option_hurdle, signal_data
from app.services.flow_strategy import Bar, Signal, detect
from app.services.trading_calendar import ET, TradingCalendarService

MINUTE = timedelta(minutes=1)
STAMP = datetime(2026, 12, 7, 9, 51, tzinfo=ET)
NOW = STAMP.replace(second=8)
CLOSE = STAMP.replace(hour=16, minute=0)
CODE = "US.SPY261211C101000"


def _breakout() -> list[Bar]:
    # Use the real 20-minute trend setup, so this also exercises the feed/strategy boundary.
    return [Bar(STAMP - n * MINUTE, 100, 100.3, 99.7, 100, 1000) for n in range(20, 0, -1)] + [
        Bar(STAMP, 100, 100.8, 99.9, 100.6, 1500)
    ]


def _quote(at=NOW, bid=1.95, symbol="SPY") -> OptionQuote:
    return OptionQuote(
        CODE.replace("SPY", symbol), bid, bid + 0.05, at, symbol, date(2026, 12, 11), 101, "CALL"
    )


def _feed() -> AsyncMock:
    feed = AsyncMock(spec=FlowQuotes)
    feed.select.return_value = _quote()
    feed.quotes.return_value = {}
    return feed


def _restart(state):
    return json.loads(json.dumps(state))


def test_eligible_blocks_open_positions_and_applies_caps_and_cooldown_from_actual_exit():
    assert eligible([], NOW)
    assert not eligible([{"entry": 2}], NOW)
    assert not eligible([{"entry": 2, "reason": "TP"}], NOW)
    gain = {"net": 5.5, "exit_at": NOW.isoformat()}
    loss = {**gain, "net": -1}
    boundary = NOW + 15 * MINUTE
    assert not eligible([gain], boundary - timedelta(seconds=1))
    assert eligible([gain], boundary)
    assert eligible([loss, gain], boundary)
    assert not eligible([loss, loss], boundary)
    assert not eligible([gain, gain, gain], boundary)


@pytest.mark.asyncio
async def test_entry_uses_ask_and_seen_minute_survives_json_restart():
    state, feed = {}, _feed()
    bars = {"SPY": _breakout()}
    await advance(state, bars, feed, NOW, CLOSE)
    state = _restart(state)
    await advance(state, bars, feed, NOW.replace(second=18), CLOSE)
    feed.select.assert_awaited_once_with("SPY", "CALL", 100.6, NOW)
    feed.quotes.assert_not_awaited()
    [trade] = state["trades"]
    assert trade["contract"] == "SPY 12/11 101C"
    assert trade["entry"] == 2.0
    assert trade["entry_at"] == NOW.isoformat()
    assert trade["signal"]["ts"] == STAMP.isoformat()
    assert state["coverage"] == ["SPY"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "quote",
    [
        None,
        _quote(STAMP - timedelta(seconds=1)),
        _quote(STAMP + timedelta(seconds=26)),
        _quote(STAMP + MINUTE),
    ],
)
async def test_failed_or_out_of_minute_entry_is_never_backfilled_after_restart(quote):
    state, feed = {}, _feed()
    feed.select.return_value = quote
    await advance(state, {"SPY": _breakout()}, feed, NOW, CLOSE)
    state = _restart(state)
    feed.select.return_value = _quote()
    await advance(state, {"SPY": _breakout()}, feed, NOW.replace(second=24), CLOSE)
    feed.select.assert_awaited_once()
    assert state["trades"] == []
    assert state["skipped"] == 1


@pytest.mark.asyncio
async def test_no_entry_from_stale_bars_unapproved_symbols_or_late_poll():
    state, feed = {}, _feed()
    await advance(state, {"SPY": _breakout()[:-1], "SPX": _breakout()}, feed, NOW, CLOSE)
    assert state["coverage"] == []
    await advance(state, {"SPY": _breakout()}, feed, NOW.replace(second=26), CLOSE)
    feed.select.assert_not_awaited()
    assert state["trades"] == []


@pytest.mark.asyncio
async def test_daily_loss_limit_is_per_symbol():
    earlier = (STAMP - 30 * MINUTE).isoformat()
    losses = [{"symbol": "SPY", "net": -10, "exit_at": earlier} for _ in range(2)]
    state, feed = {"trades": losses}, _feed()
    feed.select.return_value = _quote(symbol="QQQ")
    await advance(state, {"SPY": _breakout(), "QQQ": _breakout()}, feed, NOW, CLOSE)
    feed.select.assert_awaited_once_with("QQQ", "CALL", 100.6, NOW)
    assert [trade["symbol"] for trade in state["trades"]] == ["SPY", "SPY", "QQQ"]


@pytest.mark.asyncio
async def test_first_touch_persists_through_missing_quote_restart_and_reversal():
    bars, state, feed = _breakout(), {}, _feed()
    await advance(state, {"SPY": bars}, feed, NOW, CLOSE)
    trigger = STAMP + MINUTE
    bars.append(Bar(trigger, 101, 104, 100.5, 103, 1200))
    await advance(state, {"SPY": bars}, feed, NOW + MINUTE, CLOSE)
    [trade] = state["trades"]
    assert trade["reason"] == "TP"
    assert trade["trigger"] == trigger.isoformat()
    assert "exit_at" not in trade and "net" not in trade
    state = _restart(state)
    bars.append(Bar(trigger + MINUTE, 103, 103, 95, 96, 1500))
    feed.quotes.return_value = {CODE: _quote(trigger - timedelta(seconds=1))}
    await advance(state, {"SPY": bars}, feed, NOW + 2 * MINUTE, CLOSE)
    [trade] = state["trades"]
    assert "exit_at" not in trade and trade["reason"] == "TP"
    # Late in the minute a pending exit still retries even though entries are locked.
    retry = (NOW + 2 * MINUTE).replace(second=45)
    feed.quotes.return_value = {CODE: _quote(retry, bid=1.8)}
    await advance(state, {}, feed, retry, CLOSE)
    feed.quotes.assert_awaited_with([CODE], retry)
    assert trade["trigger"] == trigger.isoformat() and trade["reason"] == "TP"
    assert trade["exit_at"] == retry.isoformat()
    assert trade["exit"] == 1.8 and trade["net"] == -22
    restarted = _restart(state)
    await advance(restarted, {}, feed, retry, CLOSE)
    assert feed.quotes.await_count == 3 and feed.select.await_count == 1
    assert restarted["trades"] == state["trades"]


@pytest.mark.asyncio
async def test_timeout_with_no_underlying_bars_uses_current_bid_and_fees():
    state, feed = {}, _feed()
    await advance(state, {"SPY": _breakout()}, feed, NOW, CLOSE)
    timeout = NOW + 40 * MINUTE
    await advance(state, {}, feed, timeout - MINUTE, CLOSE)
    feed.quotes.assert_not_awaited()
    feed.quotes.return_value = {CODE: _quote(timeout, bid=2.72)}
    await advance(state, {}, feed, timeout, CLOSE)
    [trade] = state["trades"]
    assert trade["trigger"] == (STAMP + 40 * MINUTE).isoformat()
    assert trade["reason"] == "TIME"
    assert trade["exit"] == 2.72 and trade["net"] == 70


@pytest.mark.asyncio
async def test_early_close_marks_unpriced_without_inventing_fill_or_reopening():
    close = TradingCalendarService().session_close(date(2026, 11, 27)).astimezone(ET)
    assert close.hour == 13
    signal = Signal("trend", close - 20 * MINUTE, "CALL", 101, 99, 104, 40, "测试")
    code = "US.SPY261204C101000"
    trade = {"symbol": "SPY", "code": code, "entry": 2.0, "signal": signal_data(signal)}
    state, feed = {"trades": [trade]}, _feed()
    await advance(state, {}, feed, close - 2 * MINUTE, close)
    feed.quotes.assert_awaited_once_with([code], close - 2 * MINUTE)
    assert trade["reason"] == "CLOSE" and "unpriced" not in trade
    await advance(state, {}, feed, close, close)
    assert state["finished"] and trade["unpriced"]
    assert not {"exit_at", "exit", "net"} & trade.keys()
    restarted = _restart(state)
    await advance(restarted, {"SPY": _breakout()}, feed, NOW, CLOSE)
    assert restarted == state
    feed.select.assert_not_awaited()
    assert feed.quotes.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("symbol", ["SPY", "QQQ", "GLD"])
async def test_etf_wide_spread_is_one_direction_alert_without_option_or_future_fills(symbol):
    state, feed = {}, _feed()
    feed.select.return_value = replace(_quote(symbol=symbol), bid=1.50)
    bars = _breakout()
    await advance(state, {symbol: bars}, feed, NOW, CLOSE)
    state = _restart(state)
    await advance(state, {symbol: bars}, feed, NOW, CLOSE)
    feed.select.assert_awaited_once_with(symbol, "CALL", 100.6, NOW)
    [t] = state["trades"]
    assert t["proxy"] and "价差" in t["route_reason"]
    assert t["signal"]["max_minutes"] == 15
    assert not {"code", "contract", "entry", "exit", "net"} & t.keys()
    assert not eligible([t], STAMP + 80 * MINUTE)
    bars += [
        Bar(STAMP + MINUTE, 101, 104, 100.5, 103, 1200),
        Bar(STAMP + 2 * MINUTE, 103, 103, 95, 96, 1500),
    ]
    await advance(state, {symbol: bars}, feed, NOW + 2 * MINUTE, CLOSE)
    assert t["reason"] == "TP" and t["exit_at"] == (STAMP + MINUTE).isoformat()
    assert not {"entry", "exit", "net", "unpriced"} & t.keys()
    assert not eligible([t], STAMP + 15 * MINUTE)
    assert eligible([t], STAMP + 16 * MINUTE)
    await advance(state, {}, feed, CLOSE, CLOSE)
    feed.quotes.assert_not_awaited()
    feed.select.assert_awaited_once()
    assert t["reason"] == "TP"


@pytest.mark.asyncio
@pytest.mark.parametrize("why", ["SL", "GAP", "TIME", "CLOSE", "restart"])
async def test_proxy_resolves_only_on_etf_bars_or_a_declared_gap(why):
    state, feed = {}, _feed()
    feed.select.return_value = replace(_quote(), bid=1.20)
    bars = _breakout()
    close = STAMP + 8 * MINUTE if why == "CLOSE" else CLOSE
    await advance(state, {"SPY": bars}, feed, NOW, close)
    [t] = state["trades"]
    if why == "restart":
        await advance(state, {}, feed, close, close)
    else:
        n = 6 if why == "CLOSE" else 15
        for i in range(1, n + 1):
            low = 95 if i == 1 and why == "SL" else 100.5
            bars.append(Bar(STAMP + i * MINUTE, 100.6, 100.7, low, 100.6, 250))
        if why == "GAP":
            bars.pop(-2)
            bars[-1] = replace(bars[-1], high=120)
        await advance(state, {"SPY": bars}, feed, NOW + n * MINUTE, close)
    assert t["reason"] == ("GAP" if why == "restart" else why)
    assert "exit_at" in t and "net" not in t
    if why == "SL":
        assert not eligible([t, t], STAMP + 40 * MINUTE)
    feed.quotes.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("ticker,bid", [("SPY", 0), ("GLD", 2.01), ("AMD", 1.2)])
async def test_invalid_books_and_wide_stock_options_never_become_proxies(ticker, bid):
    feed, state = _feed(), {}
    feed.select.return_value = replace(_quote(symbol=ticker), bid=bid)
    await advance(state, {ticker: _breakout()}, feed, NOW, CLOSE)
    assert not state["trades"] and state["skipped"] == 1


@pytest.mark.asyncio
async def test_put_proxy_for_decay_and_no_new_option_when_share_filter_excludes_gld():
    bars = [replace(b, open=340, high=340.2, low=339.8, close=340) for b in _breakout()]
    bars[-1] = Bar(STAMP, 340, 340.1, 339.2, 339.4, 1700)
    feed, state = _feed(), {}
    # 29 shares and a small underlying move fail the previous stock-cost hurdle.
    assert detect(bars, "trend") is None
    sig = detect(bars, "trend", require_equity_cost=False)
    assert sig and sig.direction == "PUT"
    # Quote edge before decay is one half cent, smaller than projected time loss.
    feed.select.return_value = replace(
        _quote(symbol="GLD"),
        code="US.GLD261211P339000",
        side="PUT",
        strike=339,
        delta=-0.075 / abs(sig.target - sig.reference),
        theta=-1.0,
    )
    await advance(state, {"GLD": bars}, feed, NOW, CLOSE)
    [t] = state["trades"]
    assert t["proxy"] and "时间损耗" in t["route_reason"]
    assert t["signal"]["direction"] == "PUT"
    feed.select.return_value = replace(feed.select.return_value, delta=-0.50)
    state = {}
    await advance(state, {"GLD": bars}, feed, NOW, CLOSE)
    assert state["trades"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "delta,theta", [(None, None), (0.5, -0.5), (-0.01, -1.0), (0.01, None), (0.01, float("nan"))]
)
async def test_normal_spread_and_insufficient_or_healthy_greeks_do_not_force_proxy(delta, theta):
    state, feed = {}, _feed()
    feed.select.return_value = replace(_quote(), delta=delta, theta=theta)
    await advance(state, {"SPY": _breakout()}, feed, NOW, CLOSE)
    [t] = state["trades"]
    assert "proxy" not in t and t["entry"] == 2


@pytest.mark.parametrize("side,sign", [("CALL", 1), ("PUT", -1)])
@pytest.mark.parametrize(
    "delta,theta,reason",
    [(0.048, 0.0, "价差和手续费"), (0.056, -1.44, "时间损耗")],
)
def test_etf_option_requires_strict_edge_after_costs(side, sign, delta, theta, reason):
    # 1.875 * delta equals 0.07 spread + 0.02 fees (+ 0.015 decay in case two).
    signal = Signal("trend", STAMP, side, 100.5, 100.5 - sign, 100.5 + sign * 1.875, 40, "")
    quote = replace(_quote(), side=side, bid=1.98, ask=2.05, delta=sign * delta, theta=theta)
    assert reason in option_hurdle(signal, quote)
    assert option_hurdle(signal, replace(quote, delta=sign * (delta + 0.00001))) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["TP", "SL", "TIME", "GAP"])
async def test_etf_proxy_retries_missing_final_bar_without_moving_deadline(reason):
    signal = Signal("trend", STAMP, "CALL", 100, 99, 102, 15, "")
    state = {"trades": [{"proxy": True, "symbol": "SPY", "signal": signal_data(signal)}]}
    feed = _feed()
    deadline = STAMP + 15 * MINUTE
    bars = [Bar(STAMP + i * MINUTE, 100, 101, 100, 100, 250) for i in range(1, 16)]
    await advance(state, {"SPY": bars[:-1]}, feed, deadline.replace(second=4), CLOSE)
    assert "exit_at" not in state["trades"][0]
    state = _restart(state)
    if reason == "GAP":
        await advance(state, {}, feed, deadline.replace(second=19), CLOSE)
        assert "exit_at" not in state["trades"][0]
        await advance(state, {}, feed, deadline.replace(second=20), CLOSE)
        assert state["trades"][0]["reason"] == "GAP"
    if reason in ("TP", "GAP"):
        bars[-1] = replace(bars[-1], high=103)
    if reason == "SL":
        bars[-1] = replace(bars[-1], low=98)
    retry = deadline.replace(second=24 if reason == "GAP" else 12)
    await advance(state, {"SPY": bars}, feed, retry, CLOSE)
    [trade] = state["trades"]
    assert trade["reason"] == reason and trade["exit_at"] == deadline.isoformat()
    assert "net" not in trade
    feed.quotes.assert_not_awaited()
