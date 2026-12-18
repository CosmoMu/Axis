"""Unadjusted SPY daily closes for evaluating forecasts after each session."""

from __future__ import annotations

import asyncio
import threading
import time
from contextlib import suppress
from datetime import date, datetime, timedelta
from typing import Any

from app.integrations.spy_close_quotes import SpyCloseDataError, _positive
from app.market_intelligence.stock_analyst import market_data
from app.services.trading_calendar import TradingCalendarService

_GRACE = timedelta(minutes=5)
_MAX_DAYS = 90
_IN_FLIGHT = threading.Lock()


def _closed_sessions(first: date, last: date, now: datetime) -> set[date]:
    if (
        type(first) is not date
        or type(last) is not date
        or not isinstance(now, datetime)
        or now.utcoffset() is None
        or not 0 <= (last - first).days < _MAX_DAYS
    ):
        raise SpyCloseDataError("SPY_ACTUAL_INVALID_RANGE")
    calendar = TradingCalendarService()
    days = (first + timedelta(days=n) for n in range((last - first).days + 1))
    return {
        day
        for day in days
        if calendar.is_trading_day(day) and calendar.session_close(day) + _GRACE <= now
    }


def _parse(rows: list[dict[str, Any]], sessions: set[date]) -> dict[date, float]:
    # K_DAY time_key is the exchange-local session date at midnight.
    keys = {f"{day} 00:00:00": day for day in sessions}
    result: dict[date, float] = {}
    conflicts = set()
    for row in rows:
        day = keys.get(row.get("time_key"))
        if day is None or row.get("code") != "US.SPY":
            continue
        opened, high, low, close, volume = (
            _positive(row.get(key)) for key in ("open", "high", "low", "close", "volume")
        )
        if (
            opened is None
            or high is None
            or low is None
            or close is None
            or volume is None
            or not low <= opened <= high
            or not low <= close <= high
        ):
            continue
        if day in result and result[day] != close:
            conflicts.add(day)
        result[day] = close
    return {day: result[day] for day in sorted(result.keys() - conflicts)}


def _history(host: str, port: int, sessions: set[date]) -> dict[date, float]:
    from moomoo import RET_OK, AuType, KLType, OpenQuoteContext, Session, SysConfig

    SysConfig.enable_console_log(False)
    context = OpenQuoteContext(host=host, port=port)
    try:
        # Share Stock Analyst's history quota, but its adjusted daily bars
        # cannot be used to score the unadjusted intraday prices.
        with market_data._HISTORY_REQUEST_LOCK:
            elapsed = time.monotonic() - market_data._LAST_HISTORY_REQUEST_AT
            if elapsed < market_data._MINIMUM_HISTORY_INTERVAL_SECONDS:
                time.sleep(market_data._MINIMUM_HISTORY_INTERVAL_SECONDS - elapsed)
            market_data._LAST_HISTORY_REQUEST_AT = time.monotonic()
        status, frame, more = context.request_history_kline(
            "US.SPY",
            start=min(sessions).isoformat(),
            end=max(sessions).isoformat(),
            ktype=KLType.K_DAY,
            autype=AuType.NONE,
            session=Session.RTH,
            extended_time=False,
            max_count=_MAX_DAYS,
        )
        if status != RET_OK or more:
            raise SpyCloseDataError("SPY_ACTUAL_HISTORY_UNAVAILABLE")
        return _parse(frame.to_dict("records"), sessions)
    finally:
        with suppress(Exception):
            context.close()


def _read(host: str, port: int, first: date, last: date, now: datetime) -> dict[date, float]:
    # Cancelling the async caller cannot abort an OpenD SDK worker.
    if not _IN_FLIGHT.acquire(blocking=False):
        raise SpyCloseDataError("SPY_ACTUAL_BUSY")
    try:
        sessions = _closed_sessions(first, last, now)
        return _history(host, port, sessions) if sessions else {}
    except SpyCloseDataError:
        raise
    except Exception:
        raise SpyCloseDataError("SPY_ACTUAL_UNAVAILABLE") from None
    finally:
        _IN_FLIGHT.release()


async def actual_closes(
    host: str, port: int, first: date, last: date, now: datetime
) -> dict[date, float]:
    """Return observed unadjusted SPY closes in an inclusive 1–90 calendar-day window."""
    return await asyncio.to_thread(_read, host, port, first, last, now)
