"""Offline SPY same-day book checks. No subscriptions, network or broker context."""

from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest

from app.integrations.flow_quotes import (
    MAX_SNAPSHOT_AGE,
    FlowQuotes,
    PollQuotes,
    _parse_contract,
    budget_codes,
    entry_codes,
    lotto_codes,
)
from app.services.trading_calendar import ET

NOW = datetime(2026, 12, 16, 15, 45, 8, tzinfo=ET)
DAY = NOW.date()
CALL = "US.SPY261216C701000"
PUT = "US.SPY261216P700000"
NEXT = "US.SPY261217C701000"


def _feed(clock=NOW):
    ctx = Mock(spec=["get_market_snapshot", "close"])
    sdk = SimpleNamespace(RET_OK=0, SysConfig=Mock(), OpenQuoteContext=Mock(return_value=ctx))
    return FlowQuotes("127.0.0.1", 11111, sdk=sdk, clock=lambda: clock), ctx


def _snapshot(code=CALL, **changes):
    return (
        dict(
            code=code,
            stock_owner="US.SPY",
            option_type="CALL",
            option_contract_size=100,
            option_valid=True,
            option_strike_price=701,
            strike_time="2026-12-16",
            bid_price=0.39,
            ask_price=0.40,
            bid_vol=4,
            ask_vol=6,
            option_delta=0.37,
            option_theta=-0.5,
            volume=12500,
            option_open_interest=1250,
            update_time="2026-12-16 15:45:05",
        )
        | changes
    )


def test_nearest_at_or_just_out_of_money_keys_never_enable_ordinary_zero_dte():
    for spot in (700.1, 700.5, 700.99):
        assert lotto_codes(spot, "call", DAY) == tuple(
            f"US.SPY261216C{i}000" for i in (701, 702, 703)
        )
        assert lotto_codes(spot, "PUT", DAY) == tuple(
            f"US.SPY261216P{i}000" for i in (700, 699, 698)
        )
    assert lotto_codes(700, "CALL", DAY)[0] == "US.SPY261216C700000"
    assert lotto_codes(700, "PUT", DAY)[0] == PUT
    assert lotto_codes(1, "PUT", DAY) == ("US.SPY261216P1000",)
    assert lotto_codes(99999, "CALL", DAY) == ("US.SPY261216C99999000",)
    for invalid in (-1, 0, 100000, float("nan"), float("inf"), None):
        assert not lotto_codes(invalid, "PUT", DAY)
    assert not lotto_codes(700, "BOTH", DAY)
    assert not lotto_codes(700, "CALL", None)
    assert _parse_contract(CALL, DAY) is None
    assert not budget_codes("SPY", "CALL", 700, DAY, expiry=DAY)
    assert not entry_codes("SPY", "PUT", 700, DAY, expiry=DAY)


@pytest.mark.asyncio
async def test_one_existing_context_same_poll_cache_isolation_and_exact_quotes():
    source, ctx = _feed()
    poll = PollQuotes(source)
    keys = [*lotto_codes(700.5, "CALL", DAY), *lotto_codes(700.5, "PUT", DAY)]
    ctx.get_market_snapshot.return_value = (
        0,
        pd.DataFrame(
            [
                _snapshot(),
                _snapshot(PUT, option_type="PUT", option_strike_price=700, option_delta=-0.42),
                _snapshot(NEXT, strike_time="2026-12-17"),
            ]
        ),
    )
    assert await poll.quotes([CALL], NOW) == {}
    samples = await poll.lotto_quotes([*keys, CALL], NOW.astimezone(UTC))
    assert set(samples) == {CALL, PUT}
    assert samples[CALL].bid == 0.39 and samples[CALL].ask_size == 6
    assert samples[CALL].expiry == DAY and samples[CALL].received_at == NOW
    assert samples[PUT].side == "PUT" and samples[PUT].delta == -0.42
    assert await poll.lotto_quotes(keys, NOW) == samples
    assert await poll.quotes([PUT], NOW) == {}
    ctx.get_market_snapshot.assert_called_once_with(keys)
    assert (await poll.quotes([NEXT], NOW))[NEXT].expiry == date(2026, 12, 17)
    assert ctx.get_market_snapshot.call_count == 2
    source._sdk.OpenQuoteContext.assert_called_once()
    await source.close()


@pytest.mark.asyncio
async def test_no_foreign_symbols_future_dates_fractional_strikes_or_overlarge_batches():
    source, ctx = _feed()
    poll = PollQuotes(source)
    bad = [
        "US.QQQ261216C701000",
        "US.SPY261215P700000",
        NEXT,
        "US.SPY261216P700500",
        "US.SPXW261216P7000000",
        "bad",
        "US.SPY261216C000",
        None,
    ]
    assert await poll.lotto_quotes(bad, NOW) == {}
    assert await source.lotto_quotes(bad, NOW) == {}
    assert not await poll.lotto_quotes([f"US.SPY261216P{i}000" for i in range(699, 706)], NOW)
    assert not ctx.mock_calls
    ctx.get_market_snapshot.return_value = 0, pd.DataFrame([_snapshot()])
    assert list(await poll.lotto_quotes([*bad, CALL], NOW)) == [CALL]
    ctx.get_market_snapshot.assert_called_once_with([CALL])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {"stock_owner": "US.QQQ"},
        {"strike_time": "2026-12-17"},
        {"option_strike_price": 700},
        {"option_type": "PUT"},
        {"option_contract_size": 10},
        {"suspension": True},
        {"option_valid": False},
        {"update_time": "2026-12-16 15:44:59"},
        {"update_time": "2026-12-16 15:45:09"},
        {"bid_vol": 0},
        {"ask_vol": None},
        {"bid_vol": 1.5},
        {"ask_price": 0.37},
        {"bid_price": 0},
    ],
)
async def test_wrong_identity_invalid_depth_and_other_minutes_are_not_quotes(changes):
    source, ctx = _feed()
    ctx.get_market_snapshot.return_value = 0, pd.DataFrame([_snapshot(**changes)])
    assert not await PollQuotes(source).lotto_quotes([CALL], NOW)


@pytest.mark.asyncio
async def test_stale_or_duplicate_snapshot_never_falls_back_to_last_trade():
    source, ctx = _feed()
    ctx.get_market_snapshot.return_value = 0, pd.DataFrame([_snapshot(), _snapshot(bid_price=0.38)])
    assert not await PollQuotes(source).lotto_quotes([CALL], NOW)
    source, ctx = _feed(NOW + MAX_SNAPSHOT_AGE)
    ctx.get_market_snapshot.return_value = 0, pd.DataFrame([_snapshot(last_price=0.39)])
    assert not await PollQuotes(source).lotto_quotes([CALL], NOW)


@pytest.mark.asyncio
async def test_lotto_obeys_regular_session_and_existing_shared_rate_limit():
    source, ctx = _feed()
    poll = PollQuotes(source)
    for stamp in (
        NOW.replace(day=19),
        NOW.replace(hour=16),
        datetime(2026, 11, 27, 13, 1, tzinfo=ET),
    ):
        assert not await poll.lotto_quotes(list(lotto_codes(700, "CALL", stamp.date())), stamp)
    assert not ctx.mock_calls
    ctx.get_market_snapshot.return_value = 0, pd.DataFrame([_snapshot()])
    for _ in range(20):
        await source.quotes([NEXT], NOW)
    assert not await poll.lotto_quotes([CALL], NOW)
    assert ctx.get_market_snapshot.call_count == 20


@pytest.mark.asyncio
async def test_early_close_date_and_other_intraday_minutes_are_valid():
    for now in (NOW.replace(hour=11), datetime(2026, 11, 27, 12, 45, 8, tzinfo=ET)):
        source, ctx = _feed(now)
        code = lotto_codes(700.1, "CALL", now.date())[0]
        ctx.get_market_snapshot.return_value = (
            0,
            pd.DataFrame(
                [
                    _snapshot(
                        code,
                        strike_time=now.date().isoformat(),
                        update_time=now.strftime("%Y-%m-%d %H:%M:%S"),
                    )
                ]
            ),
        )
        assert (await PollQuotes(source).lotto_quotes([code], now))[code].timestamp == now
