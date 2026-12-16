"""Verify SPXW references with the real FLOW parsers and mocked OpenD transport."""

from copy import deepcopy
from datetime import datetime
from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pandas as pd
import pytest

from app.bot.cogs.flow import FlowCog
from app.integrations.flow_quotes import FlowQuotes
from app.services.flow import ETF_RULE
from app.services.trading_calendar import ET

NOW = datetime(2026, 12, 16, 15, 45, 9, tzinfo=ET)
SPY = "US.SPY261216C698000"
WEEKLY = "US.SPXW261216C6985000"
EXACT_X10 = "US.SPXW261216C6980000"
pytestmark = pytest.mark.asyncio


def listing(code=WEEKLY, strike=6985, **changes):
    return (
        dict(
            code=code,
            stock_owner="US..SPX",
            option_type="CALL",
            strike_time="2026-12-16",
            strike_price=strike,
            lot_size=100,
            suspension=False,
            option_settlement_mode="PM",
            option_standard_type="STANDARD",
        )
        | changes
    )


def book(code=WEEKLY, strike=6985, delta=0.47, **changes):
    return (
        dict(
            code=code,
            stock_owner="US..SPX",
            option_type="CALL",
            strike_time="2026-12-16",
            option_strike_price=strike,
            option_contract_size=100,
            option_valid=True,
            bid_price=6.5,
            ask_price=6.7,
            bid_vol=2,
            ask_vol=10,
            option_delta=delta,
            update_time="2026-12-16 15:45:08",
        )
        | changes
    )


def source(**changes):
    return book(SPY, 698, 0.46, stock_owner="US.SPY", bid_price=0.65, ask_price=0.67) | changes


def feed(rows=None, quotes=None):
    ctx = Mock(spec=["get_market_snapshot", "get_option_chain", "close"])
    sdk = SimpleNamespace(RET_OK=0, SysConfig=Mock(), OpenQuoteContext=Mock(return_value=ctx))
    ctx.get_option_chain.return_value = 0, pd.DataFrame([listing()] if rows is None else rows)
    ctx.get_market_snapshot.return_value = (
        0,
        pd.DataFrame([book(), source()] if quotes is None else quotes),
    )
    return FlowQuotes("", 11111, sdk=sdk, clock=lambda: NOW), ctx


async def test_nearest_delta_not_ten_times_and_no_cached_prices():
    fake, ctx = feed(
        [listing(), listing(EXACT_X10, 6980)], [source(), book(EXACT_X10, 6980, 0.51), book()]
    )
    value = await fake.spxw_reference(SPY, NOW)
    assert value["contract"] == "SPXW 12/16 6985C" and value["code"] == WEEKLY
    assert value["spy_delta"] == 0.46 and value["delta"] == 0.47
    assert (value["bid"], value["ask"]) == (6.5, 6.7)
    ctx.get_market_snapshot.return_value = 0, pd.DataFrame([source(), book(EXACT_X10, 6980, 0.45)])
    assert (await fake.spxw_reference(SPY, NOW))["code"] == EXACT_X10
    ctx.get_option_chain.assert_called_once_with("US..SPX", start="2026-12-16", end="2026-12-16")
    assert ctx.get_market_snapshot.call_count == 2
    assert not await fake.quotes([WEEKLY], NOW)
    assert not await fake.lotto_quotes([WEEKLY], NOW)
    assert ctx.get_market_snapshot.call_count == 2


async def test_put_with_fractional_spy_strike_and_later_expiry():
    original = "US.SPY261217P698500"
    strike = "US.SPXW261217P6995000"
    fields = dict(option_type="PUT", strike_time="2026-12-17")
    fake, _ = feed(
        [listing(strike, 6995, **fields)],
        [
            book(strike, 6995, -0.31, **fields),
            source(code=original, option_delta=-0.33, option_strike_price=698.5, **fields),
        ],
    )
    value = await fake.spxw_reference(original, NOW)
    assert value["contract"] == "SPXW 12/17 6995P" and value["delta"] == -0.31


@pytest.mark.parametrize(
    "override",
    [
        {"option_settlement_mode": "AM"},
        {"option_standard_type": "NON_STANDARD"},
        {"stock_owner": "US.SPY"},
        {"code": "US.SPX261216C6985000"},
        {"strike_time": "2026-12-17"},
        {"strike_price": 6980},
        {"option_type": "PUT"},
        {"lot_size": 10},
        {"suspension": True},
    ],
)
async def test_only_same_expiry_standard_pm_listings(override):
    fake, ctx = feed([listing(**override)])
    assert await fake.spxw_reference(SPY, NOW) is None
    ctx.get_market_snapshot.assert_not_called()


@pytest.mark.parametrize(
    "quotes",
    [
        [source(), book(option_delta=0.53)],
        [source(), book(option_delta=-0.46)],
        [source(), book(option_delta=float("nan"))],
        [source(), book(ask_vol=0)],
        [source(), book(bid_price=3.0)],
        [source(), book(), book()],
        [source(), book(update_time="2026-12-16 15:45:02")],
        [source(), book(update_time="2026-12-16 15:45:10")],
        [source(update_time="2026-12-16 15:44:50"), book()],
        [source(stock_owner="US.QQQ"), book()],
        [source(), book(stock_owner="US.SPX")],
        [source(), book(option_strike_price=7000)],
        [source(), book(option_type="PUT")],
        [book()],
        [source()],
    ],
)
async def test_bad_incomplete_or_asynchronous_quotes_omit_comparison(quotes):
    fake, _ = feed(quotes=quotes)
    assert await fake.spxw_reference(SPY, NOW) is None


async def test_preserves_production_budget_and_nonblocking_on_busy_context():
    fake, ctx = feed()
    for code in ("US.QQQ261216C698000", "US.SPY261226P698000", "US.SPY261215P698000", WEEKLY):
        assert await fake.spxw_reference(code, NOW) is None
    with fake._lock:
        assert await fake.spxw_reference(SPY, NOW) is None
    fake._snapshots.extend([monotonic()] * 8)
    assert await fake.spxw_reference(SPY, NOW) is None
    ctx.get_option_chain.assert_not_called()
    ctx.get_market_snapshot.assert_not_called()


async def test_only_new_spy_records_freeze_comparison_no_retrospective_repricing():
    fake, ctx = feed()
    cog = FlowCog(Mock(), Mock(), {}, fake, trend_enabled=True, etf_enabled=True)
    base = {"symbol": "SPY", "code": SPY, "entry_at": NOW.isoformat(), "entry_rule": ETF_RULE}
    before = {"trend": {"trades": [base.copy()]}}
    state = deepcopy(before)
    trades = state["trend"]["trades"]
    trades.extend([base | {"symbol": "QQQ"}, base | {"etf_shadow": True}, base.copy()])
    await cog._compare_spy(before, state, NOW, monotonic())
    assert all("spxw" not in trade for trade in trades[:-1])
    assert trades[-1]["spxw"]["code"] == WEEKLY
    await cog._compare_spy(deepcopy(state), state, NOW, monotonic())
    assert ctx.get_market_snapshot.call_count == 1


async def test_watch_confirm_refresh_once_and_preserve_original_on_outage():
    fake, ctx = feed()
    cog = FlowCog(Mock(), Mock(), {}, fake, trend_enabled=True, etf_enabled=True)
    item = dict(phase="watch", code=SPY, quote_at=NOW.isoformat(), ask=0.65)
    state = {"trend": {"trades": []}, "spy_lotto": item}
    await cog._compare_spy({}, state, NOW, monotonic())
    assert item["spxw"]["code"] == WEEKLY
    before = deepcopy(state)
    item.update(phase="active", entry_at=NOW.isoformat(), entry=0.75)
    ctx.get_market_snapshot.return_value = 0, pd.DataFrame([source(), book(ask_price=6.8)])
    await cog._compare_spy(before, state, NOW, monotonic())
    assert item["spxw"]["ask"] == 6.8 and item["entry"] == 0.75
    await cog._compare_spy(deepcopy(state), state, NOW, monotonic())
    assert ctx.get_market_snapshot.call_count == 2
    fake.spxw_reference = AsyncMock(side_effect=TimeoutError())
    await cog._compare_spy(before, state, NOW, monotonic())
    assert item["spxw"] is None and item["entry"] == 0.75
    await cog._compare_spy(before, state, NOW, monotonic() - 12)
    fake.spxw_reference.assert_awaited_once()


async def test_message_listener_bound_and_gated():
    cog = FlowCog(Mock(), Mock(), {}, Mock(), trend_enabled=True, etf_enabled=True)
    assert "on_message" in dict(cog.get_listeners())
    cog.lookup_spxw = AsyncMock()
    msg = Mock()
    await cog.on_message(msg)
    cog.lookup_spxw.assert_awaited_once()
    cog.etf_enabled = False
    await cog.on_message(msg)
    cog.lookup_spxw.assert_awaited_once()
