import sys
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest

from app.integrations import position_quotes
from app.integrations.moomoo_market_data import MarketDataError
from app.services.trading_calendar import ET

CALL = "US.ABC270115C50000"
END = datetime(2027, 1, 11, 12, 5, tzinfo=ET)
NOW = END + timedelta(seconds=9)


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz)


@pytest.fixture
def feed(monkeypatch):
    monkeypatch.setattr(position_quotes, "datetime", Clock)
    sdk = Mock(RET_OK=0)
    monkeypatch.setitem(sys.modules, "moomoo", sdk)
    ctx = sdk.OpenQuoteContext.return_value
    ctx.subscribe.return_value = (0, None)
    bars = pd.DataFrame(
        [
            {
                "code": "US.ABC",
                "time_key": (END + timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M:%S"),
                "open": 47,
                "low": 45,
                "high": 50,
                "close": 49 if i > 0 else 47,
                "volume": 1200,
            }
            for i in range(-5, 2)
        ]
    )
    snap = pd.DataFrame(
        [
            dict(code="US.ABC", last_price=48, update_time="2027-01-11 12:05:08"),
            dict(
                code=CALL,
                bid_price=1.15,
                ask_price=1.20,
                last_price=1.19,
                option_valid=True,
                option_strike_price=50,
                update_time="2027-01-11 12:05:05",
            ),
        ]
    )
    ctx.get_cur_kline.return_value = (0, bars)
    ctx.get_market_snapshot.return_value = (0, snap)
    return SimpleNamespace(ctx=ctx, snap=snap, bars=bars, sdk=sdk)


def read(end=END):
    return position_quotes.read_quote("test", 123, CALL, end)


def test_close_ignores_forming_minute_and_reads_both_quotes_once(feed):
    assert read() == (48, Decimal("1.15"), 47)
    feed.sdk.OpenQuoteContext.assert_called_once_with(host="test", port=123)
    feed.ctx.get_market_snapshot.assert_called_once_with(["US.ABC", CALL])
    feed.ctx.subscribe.assert_called_once_with(
        ["US.ABC"], [feed.sdk.SubType.K_1M], subscribe_push=False, session=feed.sdk.Session.RTH
    )
    feed.ctx.close.assert_called_once()


@pytest.mark.parametrize("end", [None, END - timedelta(minutes=5), END + timedelta(minutes=5)])
def test_skips_subscription_without_valid_close_request(feed, end):
    assert read(end) == (48, Decimal("1.15"), None)
    feed.ctx.subscribe.assert_not_called()
    feed.ctx.get_cur_kline.assert_not_called()


def test_no_close_from_gapped_data_or_unavailable_subscription(feed):
    feed.bars.drop(index=3, inplace=True)
    assert read() == (48, Decimal("1.15"), None)
    feed.ctx.subscribe.return_value = (-1, None)
    feed.ctx.get_cur_kline.reset_mock()
    assert read() == (48, Decimal("1.15"), None)
    feed.ctx.get_cur_kline.assert_not_called()


@pytest.mark.parametrize(
    "key,value",
    [
        ("ask_price", 1.10),
        ("option_strike_price", 51),
        ("update_time", "2027-01-11 12:04:53"),
        ("update_time", "2027-01-11 12:05:10"),
        ("bid_price", None),
        ("code", "US.XYZ270115C50000"),
    ],
)
def test_never_falls_back_to_last_trade_for_invalid_bid(feed, key, value):
    feed.snap.loc[1, key] = value
    assert read() == (48, None, 47)


@pytest.mark.parametrize(
    "key,value",
    [("last_price", None), ("update_time", "2027-01-11 12:04:53"), ("code", "US.XYZ")],
)
def test_bad_spot_fails_closed(feed, key, value):
    feed.snap.loc[0, key] = value
    with pytest.raises(MarketDataError, match="POSITION_SPOT_UNAVAILABLE"):
        read()
    feed.ctx.close.assert_called_once()


def test_no_trade_context_or_leaked_connection_on_snapshot_failure(feed):
    feed.ctx.get_market_snapshot.return_value = (-1, None)
    with pytest.raises(MarketDataError, match="MARKET_SNAPSHOT_UNAVAILABLE"):
        read()
    feed.ctx.close.assert_called_once()
    feed.sdk.OpenSecTradeContext.assert_not_called()


@pytest.mark.parametrize("seconds,expected", [(1, Decimal("1.09")), (21, None), (-3, None)])
def test_lagging_print_needs_fresh_bid_not_a_fresh_ask(feed, seconds, expected, monkeypatch):
    class Base:
        def on_recv_rsp(self, data):
            return 0, data

    # No actual sleeps on a rejected push.
    event = position_quotes.Event()
    monkeypatch.setattr(event, "wait", lambda _: event.is_set())
    monkeypatch.setattr(position_quotes, "Event", lambda: event)
    feed.sdk.OrderBookHandlerBase = Base
    feed.snap.loc[1, "update_time"] = "2027-01-11 11:44:00"
    feed.ctx.set_handler.side_effect = lambda h: h.on_recv_rsp(
        {
            "code": CALL,
            "Bid": [(1.09, 10)],
            "Ask": [(1.11, 20)],
            "svr_recv_time_bid": str((NOW - timedelta(seconds=seconds)).replace(tzinfo=None)),
            "svr_recv_time_ask": str(NOW.replace(tzinfo=None)),
        }
    )
    assert read() == (48, expected, 47)
    feed.ctx.set_handler.assert_called_once()
