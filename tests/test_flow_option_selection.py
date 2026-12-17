"""Quote-only contract selection and tracking using local OpenD responses."""

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pandas as pd
import pytest

from app.integrations.flow_quotes import FlowQuotes, OptionQuote, PollQuotes
from app.services.flow import advance
from app.services.flow_strategy import Bar, Signal
from app.services.flow_weighted import ACTIVE, TREND
from app.services.trading_calendar import ET

STAMP = datetime(2026, 12, 15, 10, 40, tzinfo=ET)
NOW = STAMP.replace(second=8)
CLOSE = STAMP.replace(hour=16, minute=0)
DAY = timedelta(days=1)
MINUTE = timedelta(minutes=1)
WED, FRI, TUE = (date(2026, 12, day) for day in (16, 18, 22))
SIGNAL = Signal("first", STAMP, "CALL", 700, 699.5, 700.75, 15, "")


def _book(strike=700, expiry=FRI, **changes):
    book = OptionQuote(
        f"US.SPY{expiry:%y%m%d}C{strike}000",
        0.99,
        1.0,
        NOW,
        "SPY",
        expiry,
        strike,
        "CALL",
        delta=0.45,
        theta=-0.10,
        bid_size=100,
        ask_size=100,
        volume=25_000,
        open_interest=20_000,
    )
    return replace(book, **changes)


def _poll(*books, dates=(FRI,)):
    source = AsyncMock(spec=FlowQuotes)
    source.expirations.return_value = dates
    source.quotes.return_value = {book.code: book for book in books}
    return PollQuotes(source)


async def _pick(poll, signal=SIGNAL, now=NOW):
    return await poll.select_budget("SPY", "CALL", 700, now, minimum=300, budget=500, signal=signal)


def _opend(clock=lambda: NOW):
    ctx = Mock(spec=["get_option_expiration_date", "get_market_snapshot", "close"])
    sdk = SimpleNamespace(RET_OK=0, SysConfig=Mock(), OpenQuoteContext=Mock(return_value=ctx))
    return FlowQuotes("localhost", 11111, sdk=sdk, clock=clock), ctx


@pytest.mark.asyncio
async def test_listed_expirations_are_unique_inclusive_and_cached_per_symbol_and_session():
    clock = NOW
    feed, ctx = _opend(lambda: clock)
    dates = (TUE, WED, FRI, WED, STAMP.date(), TUE + DAY)
    ctx.get_option_expiration_date.return_value = (
        0,
        pd.DataFrame({"strike_time": [d.isoformat() for d in dates]}),
    )
    for at in (NOW, (NOW + MINUTE).astimezone(UTC)):
        assert sorted(await feed.expirations("SPY", at)) == [WED, FRI, TUE]
    ctx.get_option_expiration_date.assert_called_once_with(code="US.SPY")
    assert sorted(await feed.expirations("QQQ", NOW)) == [WED, FRI, TUE]
    clock += DAY
    assert sorted(await feed.expirations("SPY", clock)) == [FRI, TUE, TUE + DAY]
    assert ctx.get_option_expiration_date.call_count == 3
    ctx.get_market_snapshot.assert_not_called()


@pytest.mark.asyncio
async def test_failed_calendar_falls_back_to_strictly_next_friday_even_on_friday():
    friday = NOW.replace(day=11)
    feed, ctx = _opend(lambda: friday)
    ctx.get_option_expiration_date.return_value = -1, "unavailable"
    assert await feed.expirations("SPY", friday) == ()
    book = _book(timestamp=friday)
    poll = _poll(book, dates=())
    assert await _pick(poll, replace(SIGNAL, ts=friday.replace(second=0)), friday) == book
    codes, _ = poll.source.quotes.await_args.args
    assert codes and all(code.startswith("US.SPY261218C") for code in codes)


@pytest.mark.asyncio
async def test_only_signal_path_expands_dates_and_all_plans_share_one_snapshot():
    eligible = _book(701, TUE)
    # A listed but thin near-term contract cannot suppress the qualifying later book.
    poll = _poll(_book(expiry=WED, ask_size=1), eligible, _book(), dates=(WED, TUE))
    for strategy in ("first", "trend"):
        assert await _pick(poll, replace(SIGNAL, strategy=strategy)) == eligible
    assert await poll.quotes([eligible.code], NOW) == {eligible.code: eligible}
    poll.source.quotes.assert_awaited_once()
    codes, _ = poll.source.quotes.await_args.args
    assert {code[6:12] for code in codes} == {"261216", "261222"}
    assert len(codes) == len(set(codes))
    offline = _poll(eligible, _book(), dates=(WED, TUE))
    assert await _pick(offline, None) == _book()
    offline.source.expirations.assert_not_awaited()
    assert all(
        code.startswith("US.SPY261218C") for code in offline.source.quotes.await_args.args[0]
    )


@pytest.mark.asyncio
async def test_must_cover_whole_initial_quantity_if_ask_size_is_reported():
    # $300 at $1.00 requires three contracts, and at $0.99 requires four.
    assert await _pick(_poll(_book(ask_size=2))) is None
    assert await _pick(_poll(_book(ask_size=3))) == _book(ask_size=3)
    assert await _pick(_poll(_book(bid=0.98, ask=0.99, ask_size=3))) is None
    unknown = _book(ask_size=None, bid_size=None, volume=None, open_interest=None)
    assert await _pick(_poll(unknown)) == unknown


@pytest.mark.asyncio
async def test_tight_liquid_book_beats_nearer_thin_book_at_similar_delta():
    thin = _book(bid=0.94, bid_size=4, ask_size=4, volume=8, open_interest=11)
    liquid = _book(701, delta=0.44)
    assert await _pick(_poll(thin, liquid)) == liquid


@pytest.mark.asyncio
async def test_activity_matters_even_when_spread_delta_and_depth_are_equal():
    quiet = _book(volume=1, open_interest=2)
    active = _book(701)
    assert await _pick(_poll(quiet, active)) == active


@pytest.mark.asyncio
async def test_expected_add_overshoot_changes_ranking_without_assuming_an_add():
    # Both entries cost $300. After an 8–15% move two contracts at the lower
    # premium would cover the $200 gap with less excess than two at $1.50.
    near, lower = _book(bid=1.49, ask=1.5), _book(701)
    poll = _poll(near, lower)
    assert await _pick(poll) == near
    result = await poll.select_budget(
        "SPY", "CALL", 700, NOW, minimum=300, budget=500, signal=SIGNAL, total_target=500
    )
    assert result == lower
    poll.source.quotes.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [{"theta": -5.0}, {"bid": 0.95}])
async def test_hurdle_is_applied_before_ranking_remaining_candidates(bad):
    # A $0.10 target move at 0.45 delta implies $0.045. The ATM book either
    # costs $0.05 in spread alone, or $0.01 plus 15 minutes of theta.
    signal = replace(SIGNAL, target=700.10)
    rejected, other = _book(**bad), _book(701, delta=0.44)
    assert await _pick(_poll(rejected), signal) is None
    assert await _pick(_poll(rejected, other), signal) == other


@pytest.mark.asyncio
async def test_cached_book_must_match_expiry_and_be_fresh_in_decision_minute():
    stale = _book(expiry=WED, timestamp=NOW - MINUTE)
    mismatch = replace(_book(expiry=TUE), expiry=FRI)
    assert await _pick(_poll(stale, mismatch, dates=(WED, TUE))) is None


def _snapshot(code, at, expiry, bid=0.99, ask=1.0):
    return dict(
        code=code,
        option_valid=True,
        stock_owner="US.SPY",
        option_type="CALL",
        option_strike_price=101,
        option_contract_size=100,
        strike_time=expiry.isoformat(),
        bid_price=bid,
        ask_price=ask,
        bid_vol=15,
        ask_vol=18,
        volume=10_500,
        option_open_interest=22_000,
        option_delta=0.45,
        option_theta=-0.10,
        update_time=at.strftime("%Y-%m-%d %H:%M:%S"),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("plan,expiry", [(ACTIVE, WED), (TREND, TUE)])
async def test_non_friday_book_tracked_through_restart_and_exact_contract_exit(plan, expiry):
    clock = NOW
    feed, ctx = _opend(lambda: clock)
    ctx.get_option_expiration_date.return_value = 0, pd.DataFrame({"strike_time": [str(expiry)]})
    code = f"US.SPY{expiry:%y%m%d}C101000"
    ctx.get_market_snapshot.return_value = 0, pd.DataFrame([_snapshot(code, NOW, expiry)])
    rows = [Bar(STAMP - i * MINUTE, 100, 100.3, 99.7, 100, 1000) for i in range(69, 0, -1)]
    rows.append(Bar(STAMP, 100, 100.8, 99.9, 100.7, 1700))
    opts = dict(weighted=True, quotes_only=True, budgeted=True, plan=plan)
    state, poll = {}, PollQuotes(feed)
    await advance(state, {"SPY": rows}, poll, clock, CLOSE, **opts)
    state = json.loads(json.dumps(state))
    [trade] = state["trades"]
    assert trade["code"] == code and trade["entry"] == 1.0
    [book] = (await poll.quotes([code], NOW)).values()
    assert (book.bid_size, book.ask_size, book.volume, book.open_interest) == (
        15,
        18,
        10_500,
        22_000,
    )
    ctx.get_market_snapshot.assert_called_once()

    clock += trade["signal"]["max_minutes"] * MINUTE
    for row in (_snapshot(code, NOW, expiry), _snapshot(code, clock, FRI)):
        ctx.get_market_snapshot.return_value = 0, pd.DataFrame([row])
        await advance(state, {}, PollQuotes(feed), clock, CLOSE, **opts)
        assert trade["comparisons"]["risk30"]["reason"] == "TIME"
        assert "exit" not in trade
        if clock.second >= 16:
            assert trade["reason"] == "HOLD_DATA"
        clock += timedelta(seconds=8)
    ctx.get_market_snapshot.return_value = (
        0,
        pd.DataFrame([_snapshot(code, clock, expiry, 1.2, 1.22)]),
    )
    await advance(state, {}, PollQuotes(feed), clock, CLOSE, **opts)
    ctx.get_market_snapshot.assert_called_with([code])
    assert trade["reason"] == "HOLD_DATA"
    assert trade["exit"] == 1.2 and trade["exit_at"] == clock.isoformat()
    assert "net" not in trade
