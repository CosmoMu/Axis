"""Premarket observations must belong to the requested instrument and session."""

import asyncio
import sys
import threading
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.integrations.flow_premarket import DailyBar, MarketInput, fetch
from app.market_intelligence.stock_analyst import market_data
from app.services.trading_calendar import ET

_NOW = datetime(2026, 12, 21, 9, 15, 12, tzinfo=ET)
_PRIOR = date(2026, 12, 18)
_SPY, _QQQ, _SPX = "US.SPY", "US.QQQ", "US..SPX"


def _row(code, day, stamp="00:00:00", **updates):
    return (
        dict(
            code=code,
            time_key=f"{day} {stamp}",
            open=102.0,
            high=105.0,
            low=101.0,
            close=104.0,
            volume=100,
        )
        | updates
    )


@pytest.fixture
def provider(monkeypatch):
    data = {}
    for code in (_SPY, _QQQ, _SPX):
        data[code, "day"] = [
            _row(code, _PRIOR - timedelta(days=n), volume=None if code == _SPX else 100)
            for n in range(32)
        ]
        data[code, "minute"] = [_row(code, _NOW.date(), "09:15:00", close=103.25)]

    def read(code, *, ktype, **kwargs):
        rows = data[code, ktype]
        if isinstance(rows, Exception):
            raise rows
        if isinstance(rows, tuple):
            return rows
        return 0, SimpleNamespace(to_dict=lambda fmt: rows), None

    context = Mock(spec=["get_history_kl_quota", "request_history_kline", "close"])
    context.get_history_kl_quota.return_value = 0, (0, 3, [])
    context.request_history_kline.side_effect = read
    sdk = SimpleNamespace(
        RET_OK=0,
        SysConfig=SimpleNamespace(enable_console_log=Mock()),
        KLType=SimpleNamespace(K_DAY="day", K_1M="minute"),
        AuType=SimpleNamespace(NONE="none"),
        Session=SimpleNamespace(RTH="regular", ETH="extended"),
        OpenQuoteContext=Mock(return_value=context),
    )
    monkeypatch.setitem(sys.modules, "moomoo", sdk)
    monkeypatch.setattr(market_data, "_MINIMUM_HISTORY_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(market_data, "_LAST_HISTORY_REQUEST_AT", 0)
    return sdk, context, data


@pytest.mark.asyncio
async def test_daily_unadjusted_sessions_and_only_etf_premarket(provider):
    sdk, context, data = provider
    data[_SPY, "day"].append(_row(_SPY, _NOW.date(), close=105.0))
    result = await fetch("localhost", 12345, _NOW.astimezone(UTC))
    sdk.OpenQuoteContext.assert_called_once_with(host="localhost", port=12345)
    context.get_history_kl_quota.assert_called_once_with(get_detail=True)
    context.close.assert_called_once()
    assert set(result) == {"SPX", "SPY", "QQQ"}
    bars = result["SPY"].bars
    assert len(bars) == 20 and bars[0].day == date(2026, 11, 20)
    assert bars[-1] == DailyBar(_PRIOR, 105, 101, 104)
    assert all(bar.day.weekday() < 5 and bar.day != date(2026, 11, 26) for bar in bars)
    assert result["SPX"] == MarketInput(bars)
    assert result["SPY"] == result["QQQ"] == MarketInput(bars, 103.25, _NOW.replace(second=0))
    assert len(context.request_history_kline.call_args_list) == 5
    for call in context.request_history_kline.call_args_list:
        kwargs = call.kwargs
        assert kwargs["autype"] == "none"
        if kwargs["ktype"] == "day":
            assert kwargs["start"] == "2026-11-20" and kwargs["end"] == "2026-12-18"
            assert kwargs["session"] == "regular" and not kwargs["extended_time"]
        else:
            assert call.args[0] in {_SPY, _QQQ}
            assert kwargs["start"] == kwargs["end"] == "2026-12-21"
            assert kwargs["session"] == "extended" and kwargs["extended_time"]
    assert market_data._LAST_HISTORY_REQUEST_AT > 0


@pytest.mark.asyncio
async def test_holiday_weekend_and_incomplete_history(provider):
    sdk, context, data = provider
    for t in (
        _NOW.replace(day=19),
        _NOW.replace(day=25),
        _NOW.replace(hour=3),
        _NOW.replace(minute=30),
        _NOW.replace(tzinfo=None),
    ):
        assert await fetch("", 0, t) == {}
    sdk.OpenQuoteContext.assert_not_called()
    # Monday after Thanksgiving, previous session was the shortened Friday.
    now = _NOW.replace(month=11, day=30)
    data[_QQQ, "day"].append(_row(_QQQ, "2026-11-27", close=103.0))
    data[_SPX, "day"] = [_row(_SPY, "2026-11-27")]
    result = await fetch("", 0, now)
    assert set(result) == {"SPY"}
    assert result["SPY"].bars[-1].day == date(2026, 11, 27)
    assert result["SPY"].bars[-2].day == date(2026, 11, 25)
    context.close.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid",
    [
        {"open": None},
        {"high": float("inf")},
        {"close": float("nan")},
        {"low": 103},
        {"code": _QQQ},
        {"volume": 0},
        {"close": 106},
        {"time_key": "2026-12-18 12:00:00"},
    ],
)
async def test_no_stale_substitution_or_bridging_holes(provider, invalid):
    _, _, data = provider
    data[_SPY, "day"][0].update(invalid)
    data[_QQQ, "day"][7].update(volume=-1)
    data[_SPX, "day"][4].update(low=106.0)
    result = await fetch("", 0, _NOW)
    assert set(result) == {"QQQ"} and len(result["QQQ"].bars) == 5


@pytest.mark.asyncio
async def test_minutes_exclude_future_stale_wrong_code_and_conflicts(provider):
    _, _, data = provider
    bad = [
        _row(_SPY, _PRIOR, "09:15:00"),
        _row(_SPY, _NOW.date(), "09:10:00"),
        _row(_SPY, _NOW.date(), "09:15:00", volume=0),
        _row(_SPY, _NOW.date(), "09:16:00"),
        _row(_QQQ, _NOW.date(), "09:15:00"),
        _row(_SPY, _NOW.date(), "09:14:00"),
        _row(_SPY, _NOW.date(), "09:14:00", close=105),
    ]
    data[_SPY, "minute"] = bad
    data[_QQQ, "minute"] = RuntimeError("extended market missing")
    result = await fetch("", 0, _NOW)
    assert result["SPY"].pre_at is None and result["SPY"].pre_price is None
    assert result["QQQ"].pre_price is None
    bad.append(_row(_SPY, _NOW.date(), "09:13:00", close=103))
    result = await fetch("", 0, _NOW)
    assert result["SPY"].pre_at == _NOW.replace(minute=13, second=0)
    assert result["SPY"].pre_price == 103


@pytest.mark.asyncio
async def test_sdk_errors_and_low_quota_preserve_independent_symbols(provider, caplog):
    _, context, data = provider
    data[_SPX, "day"] = (-1, "private sdk detail", None)
    data[_SPY, "day"] = RuntimeError("private sdk detail")
    assert set(await fetch("", 0, _NOW)) == {"QQQ"}
    assert "private sdk detail" not in caplog.text
    context.request_history_kline.reset_mock()
    context.get_history_kl_quota.return_value = (0, (1, 0, [{"code": _QQQ}]))
    assert set(await fetch("", 0, _NOW)) == {"QQQ"}
    assert all(call.args[0] == _QQQ for call in context.request_history_kline.call_args_list)
    context.get_history_kl_quota.return_value = (-1, "private sdk detail")
    assert await fetch("", 0, _NOW) == {}
    assert context.close.call_count == 3


@pytest.mark.asyncio
async def test_cancelling_waiter_does_not_start_duplicate_sdk_worker(provider):
    sdk, context, _ = provider
    started, release, closed = threading.Event(), threading.Event(), threading.Event()

    def waiting(**kwargs):
        started.set()
        release.wait(timeout=3)
        return -1, None

    context.get_history_kl_quota.side_effect = waiting
    context.close.side_effect = closed.set
    task = asyncio.create_task(fetch("", 0, _NOW))
    try:
        assert await asyncio.to_thread(started.wait, 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await fetch("", 0, _NOW) == {}
        sdk.OpenQuoteContext.assert_called_once()
    finally:
        release.set()
        assert await asyncio.to_thread(closed.wait, 1)
