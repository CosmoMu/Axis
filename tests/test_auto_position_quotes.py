"""Transport, identity and freshness checks for the read-only portfolio feed."""

import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest

from app.integrations import position_quotes as quotes
from app.services.trading_calendar import ET

END = datetime(2027, 1, 11, 9, 45, tzinfo=ET)
NOW = END + timedelta(seconds=5)
STOCK = "US.ABC"
CALL = "US.ABC270111C50000"
PUT = "US.ABC270115P52500"
SPXW = "US.SPXW270111C7025000"
INDEX = "US..SPX"
SPY = "US.SPY"


def contract(code, owner, expiry, side, strike, bid):
    return dict(
        code=code,
        stock_owner=owner,
        option_type=side,
        strike_time=expiry,
        option_valid=True,
        option_strike_price=strike,
        option_contract_size=100,
        update_time="2027-01-11 09:45:04",
        bid_price=bid,
        ask_price=bid + 0.02,
        bid_vol=2,
        ask_vol=3,
        suspension=False,
    )


def minute(code, i):
    return dict(
        code=code,
        time_key=f"2027-01-11 09:{i:02d}:00",
        open=47,
        high=49,
        low=45,
        close=46 if i <= 45 else 48,
        volume=100,
    )


@pytest.fixture
def feed(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)

    monkeypatch.setattr(quotes, "datetime", Clock)
    sdk = Mock(RET_OK=0)
    monkeypatch.setitem(sys.modules, "moomoo", sdk)
    ctx = sdk.OpenQuoteContext.return_value
    ctx.subscribe.return_value = 0, None
    bars = [minute(STOCK, i) for i in range(30, 47)]
    ctx.get_cur_kline.side_effect = lambda root, *_: (
        0,
        pd.DataFrame([r | {"code": root} for r in bars]),
    )
    rows = {
        STOCK: dict(
            code=STOCK,
            update_time="2027-01-11 09:45:03",
            last_price=47.2,
            bid_price=47.1,
            ask_price=47.3,
            bid_vol=2,
            ask_vol=2,
            suspension=False,
        ),
        CALL: contract(CALL, STOCK, "2027-01-11", "CALL", 50, 1.19),
        PUT: contract(PUT, STOCK, "2027-01-15", "PUT", 52.5, 5.65),
        SPXW: contract(SPXW, INDEX, "2027-01-11", "CALL", 7025, 8.65),
        INDEX: dict(code=INDEX, last_price=7017.08, update_time="2027-01-11 09:45:04"),
    }
    ctx.get_market_snapshot.side_effect = lambda keys: (
        0,
        pd.DataFrame([rows[k] for k in keys if k in rows]),
    )
    return SimpleNamespace(ctx=ctx, sdk=sdk, bars=bars, rows=rows)


def read(codes, bars=(), end=END):
    return quotes.read_positions("test", 123, codes, bars, end)


def test_same_root_shares_puts_and_calls_share_one_quote_and_candle_read(feed):
    data = read((STOCK, CALL, CALL, PUT), (CALL, PUT, "US.OTHER"), END.astimezone(UTC))
    assert set(data) == {STOCK, CALL, PUT}
    assert data[STOCK].spot == data[CALL].spot == data[PUT].spot == Decimal("47.2")
    assert data[STOCK].bid == Decimal("47.1")
    assert data[CALL].bid == Decimal("1.19")
    assert data[PUT].bid == Decimal("5.65")
    assert not data[STOCK].bars
    assert data[CALL].bars is data[PUT].bars
    bars = data[CALL].bars
    assert len(bars) == 15 and bars[0].ts.minute == 31
    assert bars[-1].ts == END and bars[-1].close == 46
    feed.sdk.OpenQuoteContext.assert_called_once_with(host="test", port=123)
    feed.ctx.get_market_snapshot.assert_called_once_with([STOCK, CALL, PUT])
    feed.ctx.get_cur_kline.assert_called_once()
    feed.ctx.subscribe.assert_called_once_with(
        [STOCK], [feed.sdk.SubType.K_1M], subscribe_push=False, session=feed.sdk.Session.RTH
    )
    feed.ctx.close.assert_called_once()
    feed.sdk.OpenSecTradeContext.assert_not_called()


@pytest.mark.parametrize("alias", ["US.SPX", "US.SPXW", INDEX])
def test_direct_index_requests_and_legacy_levels_still_use_spx(feed, alias):
    data = quotes.read_positions("test", 123, (SPXW, alias), (SPXW, alias), END, spxw_proxy=False)
    assert data[SPXW].bid == Decimal("8.65")
    assert data[SPXW].spot == data[alias].spot == Decimal("7017.08")
    assert data[alias].bid is None
    assert data[SPXW].bars is data[alias].bars
    assert feed.ctx.get_cur_kline.call_args.args[0] == INDEX
    assert [args.args[0] for args in feed.ctx.get_market_snapshot.call_args_list] == [
        [SPXW],
        [INDEX],
    ]


def test_spxw_calls_and_puts_only_use_spy_for_market_structure(feed):
    put = "US.SPXW270111P7050000"
    feed.rows[put] = contract(put, INDEX, "2027-01-11", "PUT", 7050, 3.52)
    feed.rows[SPY] = dict(feed.rows[STOCK], code=SPY, last_price=701.11)
    keys = (SPXW, put, SPY)
    data = read(keys, keys)
    assert data[SPXW].spot == data[put].spot == data[SPY].spot == Decimal("701.11")
    assert data[SPXW].bars is data[put].bars is data[SPY].bars
    assert len(data[SPXW].bars) == 15
    assert data[SPXW].bid == Decimal("8.65") and data[put].bid == Decimal("3.52")
    feed.ctx.get_market_snapshot.assert_called_once_with([SPY, SPXW, put])
    feed.ctx.get_cur_kline.assert_called_once()
    assert feed.ctx.get_cur_kline.call_args.args[0] == SPY
    feed.rows[SPXW]["stock_owner"] = SPY
    assert read((SPXW,))[SPXW].bid is None


def test_live_spx_and_spxw_positions_get_distinct_candles(feed):
    direct = "US.SPX270111C7025000"
    feed.rows[direct] = dict(feed.rows[SPXW], code=direct)
    feed.rows[SPY] = dict(feed.rows[STOCK], code=SPY, last_price=701.11)
    data = read((direct, SPXW), (direct, SPXW))
    assert data[direct].spot == Decimal("7017.08")
    assert data[SPXW].spot == Decimal("701.11")
    assert data[direct].bars is not data[SPXW].bars
    assert {call.args[0] for call in feed.ctx.get_cur_kline.call_args_list} == {INDEX, SPY}


def test_missing_spy_and_index_data_never_substitute_a_contract_bid(feed):
    def snapshots(codes):
        if INDEX in codes:
            raise RuntimeError("Index permission denied")
        if SPY in codes:
            return -1, "SPY unavailable"
        return 0, pd.DataFrame([feed.rows[c] for c in codes])

    feed.ctx.get_market_snapshot.side_effect = snapshots
    feed.ctx.subscribe.side_effect = lambda codes, *a, **kw: (-1 if INDEX in codes else 0, None)
    get_bars = feed.ctx.get_cur_kline.side_effect
    feed.ctx.get_cur_kline.side_effect = lambda code, *a: (
        (-1, None) if code == SPY else get_bars(code, *a)
    )
    data = read((SPXW, CALL, INDEX), (SPXW, CALL, INDEX))
    assert data[SPXW] == quotes.PositionQuote(None, Decimal("8.65"), ())
    assert data[CALL].bars and data[CALL].spot and data[CALL].bid
    feed.rows[SPXW]["stock_owner"] = "US.SPY"
    assert read((SPXW,))[SPXW].bid is None


def test_missing_spot_does_not_replace_option_bid_or_real_completed_candles(feed):
    feed.rows[STOCK]["update_time"] = "2027-01-11 09:44:00"
    sample = read((PUT,), (PUT,))[PUT]
    assert sample.spot is None and sample.bid == Decimal("5.65")
    assert sample.bars[-1].ts == END
    feed.ctx.get_market_snapshot.side_effect = RuntimeError()
    sample = read((PUT,), (PUT,))[PUT]
    assert sample.spot is sample.bid is None
    assert sample.bars[-1].ts == END


def test_no_bad_or_expired_instrument_uses_a_subscription(feed):
    assert not read(("HK.ABC", "US.ABC270110P123000", "US.ABC271412C54000", "US.???"))
    feed.sdk.OpenQuoteContext.assert_not_called()
    with pytest.raises(ValueError):
        read((CALL,), (CALL,), END.replace(tzinfo=None))
    for stamp in [END - timedelta(minutes=5), END + timedelta(minutes=5), NOW]:
        assert not read((CALL,), (CALL,), stamp)[CALL].bars
    feed.ctx.subscribe.assert_not_called()


def test_partial_day_only_five_complete_minutes_without_gaps(feed):
    feed.bars.pop(3)
    assert len(read((CALL,), (CALL,))[CALL].bars) == 5
    feed.bars.pop(-3)
    quote = read((CALL,), (CALL,))[CALL]
    assert quote.bars == ()
    assert quote.bid == Decimal("1.19")


@pytest.mark.parametrize(
    "override",
    [
        {"option_type": "CALL"},
        {"stock_owner": "US.SPY"},
        {"option_strike_price": 52},
        {"strike_time": "2027-01-11"},
        {"option_valid": False},
        {"suspension": True},
        {"bid_vol": 0},
        {"bid_price": 7.50},
        {"bid_price": 0},
        {"ask_price": float("nan")},
        {"update_time": "2027-01-11 09:45:06"},
    ],
)
def test_mismatched_or_invalid_bids_are_isolated(feed, override):
    feed.rows[PUT].update(override)
    data = read((PUT, CALL))
    assert data[PUT].bid is None
    assert data[CALL].bid == Decimal("1.19")
    feed.ctx.subscribe.assert_not_called()


def test_multiple_lagging_prints_share_one_bounded_subscription_and_no_fabricated_bid(
    feed, monkeypatch
):
    class Base:
        def on_recv_rsp(self, data):
            return 0, data

    def push(handler):
        for code, seconds in [(CALL, 1), (PUT, 16), (SPXW, 0)]:
            handler.on_recv_rsp(
                {
                    "code": code,
                    "Bid": [(1.21, 10)],
                    "Ask": [(1.22, 5)],
                    "svr_recv_time_bid": str(
                        (NOW - timedelta(seconds=seconds)).replace(tzinfo=None)
                    ),
                    "svr_recv_time_ask": str(NOW.replace(tzinfo=None)),
                }
            )

    event = Mock()
    monkeypatch.setattr(quotes, "Event", lambda: event)
    feed.sdk.OrderBookHandlerBase = Base
    feed.ctx.set_handler.side_effect = push
    for code in [CALL, PUT]:
        feed.rows[code]["update_time"] = "2027-01-11 09:31:04"
    data = read((CALL, PUT))
    assert data[CALL].bid == Decimal("1.21")
    assert data[PUT].bid is None
    feed.ctx.subscribe.assert_called_once_with(
        [CALL, PUT], [feed.sdk.SubType.ORDER_BOOK], subscribe_push=True
    )
    event.wait.assert_called_once_with(2)
