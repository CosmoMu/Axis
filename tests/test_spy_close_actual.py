"""Only finished SPY sessions can be scored against unadjusted daily closes."""

import sys
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.integrations.spy_close_actual import actual_closes
from app.integrations.spy_close_quotes import SpyCloseDataError
from app.market_intelligence.stock_analyst import market_data
from app.services.trading_calendar import ET

_FRIDAY = date(2026, 12, 18)
_HALF_DAY = date(2026, 11, 27)
_NOW = datetime(2026, 12, 18, 16, 5, tzinfo=ET)


def _row(day, **changes):
    return (
        dict(
            code="US.SPY",
            time_key=f"{day} 00:00:00",
            open=724.0,
            high=726.5,
            low=723.5,
            close=725.0,
            volume=250_000,
            last_close=719.14,
        )
        | changes
    )


@pytest.fixture
def history(monkeypatch):
    rows = []
    context = Mock(spec=["request_history_kline", "close"])
    frame = Mock(spec=["to_dict"])
    frame.to_dict.return_value = rows
    context.request_history_kline.return_value = (0, frame, None)
    sdk = SimpleNamespace(
        RET_OK=0,
        SysConfig=SimpleNamespace(enable_console_log=Mock()),
        KLType=SimpleNamespace(K_DAY="day"),
        AuType=SimpleNamespace(NONE="none"),
        Session=SimpleNamespace(RTH="regular"),
        OpenQuoteContext=Mock(return_value=context),
    )
    monkeypatch.setitem(sys.modules, "moomoo", sdk)
    monkeypatch.setattr(market_data, "_MINIMUM_HISTORY_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(market_data, "_LAST_HISTORY_REQUEST_AT", 0)
    return sdk, context, rows


@pytest.mark.asyncio
@pytest.mark.parametrize("day,close_hour", [(_FRIDAY, 16), (_HALF_DAY, 13)])
async def test_session_specific_grace_before_request(history, day, close_hour):
    sdk, context, rows = history
    rows.append(_row(day))
    eligible = datetime(day.year, day.month, day.day, close_hour, 5, tzinfo=ET).astimezone(UTC)
    assert await actual_closes("", 0, day, day, eligible - timedelta(seconds=1)) == {}
    sdk.OpenQuoteContext.assert_not_called()
    assert await actual_closes("", 0, day, day, eligible) == {day: 725.0}
    context.request_history_kline.assert_called_once_with(
        "US.SPY",
        start=day.isoformat(),
        end=day.isoformat(),
        ktype="day",
        autype="none",
        session="regular",
        extended_time=False,
        max_count=90,
    )
    context.close.assert_called_once()


@pytest.mark.asyncio
async def test_one_bounded_call_skips_today_holidays_weekends_missing_and_conflicts(history):
    _, context, rows = history
    yesterday = _FRIDAY - timedelta(days=1)
    wednesday = _FRIDAY - timedelta(days=2)
    rows.extend(
        [
            _row(_FRIDAY),
            _row(yesterday),
            _row(yesterday),
            _row(wednesday),
            _row(wednesday, close=726),
            _row(_HALF_DAY, close=723.81),
            _row(_HALF_DAY - timedelta(days=1)),  # Thanksgiving
            _row(_HALF_DAY + timedelta(days=1)),  # Saturday
            _row(_FRIDAY - timedelta(days=90)),  # outside request
        ]
    )
    observed = await actual_closes(
        "", 0, _FRIDAY - timedelta(days=89), _FRIDAY, _NOW - timedelta(hours=1)
    )
    assert observed == {_HALF_DAY: 723.81, yesterday: 725.0}
    context.request_history_kline.assert_called_once()
    assert context.request_history_kline.call_args.kwargs["end"] == yesterday.isoformat()
    context.close.assert_called_once()


@pytest.mark.asyncio
async def test_wrong_instrument_stale_or_invalid_daily_rows_never_supply_fallback(history):
    _, _, rows = history
    rows.extend(
        [
            _row(_FRIDAY, code="US.QQQ"),
            _row(_FRIDAY - timedelta(days=1)),
            _row(_FRIDAY, time_key="2026-12-18 16:00:01"),
            _row(_FRIDAY, close=None),
            _row(_FRIDAY, close=0),
            _row(_FRIDAY, close=float("nan")),
            _row(_FRIDAY, open=float("inf")),
            _row(_FRIDAY, low=725.10),
            _row(_FRIDAY, high=724.99),
            _row(_FRIDAY, volume=0),
            {"code": "US.SPY", "time_key": f"{_FRIDAY} 00:00:00", "last_close": 500.0},
        ]
    )
    assert await actual_closes("", 0, _FRIDAY, _FRIDAY, _NOW) == {}


@pytest.mark.asyncio
async def test_invalid_ranges_and_weekends_never_reach_opend(history):
    sdk, _, _ = history
    for start, end, now in (
        (_FRIDAY, _HALF_DAY, _NOW),
        (_FRIDAY - timedelta(days=90), _FRIDAY, _NOW),
        (_FRIDAY, _FRIDAY, _NOW.replace(tzinfo=None)),
    ):
        with pytest.raises(SpyCloseDataError, match="INVALID_RANGE"):
            await actual_closes("", 0, start, end, now)
    sat = _FRIDAY + timedelta(days=1)
    assert await actual_closes("", 0, sat, sat, _NOW + timedelta(days=2)) == {}
    sdk.OpenQuoteContext.assert_not_called()


@pytest.mark.asyncio
async def test_opend_error_payload_not_exposed_and_context_closed(history):
    _, context, _ = history
    context.request_history_kline.return_value = (1, "internal payload", None)
    with pytest.raises(SpyCloseDataError, match="^SPY_ACTUAL_HISTORY_UNAVAILABLE$"):
        await actual_closes("", 0, _FRIDAY, _FRIDAY, _NOW)
    context.request_history_kline.side_effect = RuntimeError("provider trace")
    with pytest.raises(SpyCloseDataError, match="^SPY_ACTUAL_UNAVAILABLE$"):
        await actual_closes("", 0, _FRIDAY, _FRIDAY, _NOW)
    assert context.close.call_count == 2
