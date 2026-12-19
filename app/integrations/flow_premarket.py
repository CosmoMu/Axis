"""Read-only, unadjusted Moomoo history for private daily and weekly plans."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from contextlib import suppress
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from datetime import time as clock
from typing import Any

from app.integrations.spy_close_quotes import _positive
from app.market_intelligence.stock_analyst import market_data
from app.services.flow_opening import previous_session
from app.services.flow_strategy import _close
from app.services.trading_calendar import ET

log = logging.getLogger(__name__)
_CODES = {"SPY": "US.SPY", "QQQ": "US.QQQ"}
_IN_FLIGHT = threading.Lock()


@dataclass(frozen=True, slots=True)
class DailyBar:
    day: date
    high: float
    low: float
    close: float


@dataclass(frozen=True, slots=True)
class MarketInput:
    bars: tuple[DailyBar, ...]
    pre_price: float | None = None
    pre_at: datetime | None = None


def _history(
    context: Any, code: str, start: date, end: date, *, minute: bool = False
) -> dict[str, tuple[float, float, float]]:
    from moomoo import RET_OK, AuType, KLType, Session

    # Share the request interval with Stock Analyst and SPY close reconciliation.
    with market_data._HISTORY_REQUEST_LOCK:
        elapsed = time.monotonic() - market_data._LAST_HISTORY_REQUEST_AT
        if elapsed < market_data._MINIMUM_HISTORY_INTERVAL_SECONDS:
            time.sleep(market_data._MINIMUM_HISTORY_INTERVAL_SECONDS - elapsed)
        market_data._LAST_HISTORY_REQUEST_AT = time.monotonic()
    try:
        status, frame, more = context.request_history_kline(
            code,
            start=start.isoformat(),
            end=end.isoformat(),
            ktype=KLType.K_1M if minute else KLType.K_DAY,
            autype=AuType.NONE,
            session=Session.ETH if minute else Session.RTH,
            extended_time=minute,
            max_count=1000,
        )
        if status != RET_OK or more:
            return {}
        return _values(code, frame.to_dict("records"))
    except Exception as exc:
        log.warning(
            "event=flow_premarket_read_failed code=%s error_type=%s", code, type(exc).__name__
        )
        return {}


def _values(code: str, rows: list[dict]) -> dict[str, tuple[float, float, float]]:
    values = {}
    conflicts = set()
    for row in rows:
        stamp = row.get("time_key")
        if not isinstance(stamp, str) or row.get("code") != code:
            continue
        if _positive(row.get("volume")) is None:
            continue
        opened, high, low, close = (_positive(row.get(k)) for k in ("open", "high", "low", "close"))
        if not (
            opened and high and low and close and low <= opened <= high and low <= close <= high
        ):
            continue
        value = (high, low, close)
        if stamp in values and values[stamp] != value:
            conflicts.add(stamp)
        values[stamp] = value
    return {k: v for k, v in values.items() if k not in conflicts}


def _periods(last: date, weekly: bool) -> list[tuple[date, ...]]:
    """Newest period first, with all required trading sessions in chronological order."""
    if not _close(last):
        return []
    periods = []
    if weekly:
        monday = last - timedelta(days=last.weekday())
        for _ in range(20):
            dates = (monday + timedelta(days=n) for n in range(7))
            week = tuple(d for d in dates if _close(d))
            if not week:
                break
            if week[-1] > last:
                return []  # Midweek. A holiday Friday can make Thursday the last session.
            periods.append(week)
            monday -= timedelta(weeks=1)
    else:
        for _ in range(20):
            periods.append((last,))
            last = previous_session(last)
    return periods


def _symbol(
    context: Any, code: str, periods: list[tuple[date, ...]], now: datetime | None
) -> MarketInput | None:
    daily = _history(context, code, periods[-1][0], periods[0][-1])
    bars = []
    for dates in periods:
        try:
            rows = [daily[f"{day} 00:00:00"] for day in dates]
        except KeyError:
            break  # Stop at the first gap, even if only one session of a week is missing.
        high = max(row[0] for row in rows)
        low = min(row[1] for row in rows)
        bars.append(DailyBar(dates[-1], high, low, rows[-1][2]))
    if len(bars) < 5:
        return None
    history = tuple(reversed(bars))
    if now is not None:
        # OpenD timestamps US bars at the end of the minute. The generic snapshot
        # timestamp does not certify the time of its separate pre_price field.
        intraday = _history(context, code, now.date(), now.date(), minute=True)
        at = now.replace(second=0, microsecond=0)
        while at.time() > clock(4) and now - at <= timedelta(minutes=5):
            item = intraday.get(at.strftime("%Y-%m-%d %H:%M:%S"))
            if item:
                return MarketInput(history, item[2], at)
            at -= timedelta(minutes=1)
    return MarketInput(history)


def _read(
    host: str, port: int, last: date, weekly: bool, now: datetime | None
) -> dict[str, MarketInput]:
    from moomoo import RET_OK, OpenQuoteContext, SysConfig

    periods = _periods(last, weekly)
    if not periods:
        return {}
    SysConfig.enable_console_log(False)
    context = OpenQuoteContext(host=host, port=port)
    try:
        status, quota = context.get_history_kl_quota(get_detail=True)
        if status != RET_OK:
            return {}
        _, remaining, details = quota
        covered = {item["code"] for item in details}
        result = {}
        for symbol, code in _CODES.items():
            # Only a new security consumes quota. Both periods share that slot.
            if code not in covered:
                if remaining <= 0:
                    continue
                remaining -= 1
            data = _symbol(context, code, periods, now)
            if data:
                result[symbol] = data
        return result
    finally:
        with suppress(Exception):
            context.close()


def _guarded(
    host: str, port: int, last: date, weekly: bool, now: datetime | None = None
) -> dict[str, MarketInput]:
    # Cancelling the asyncio caller does not stop a running SDK call.
    if not _IN_FLIGHT.acquire(blocking=False):
        return {}
    try:
        return _read(host, port, last, weekly, now)
    except Exception as exc:
        log.warning("event=flow_premarket_unavailable error_type=%s", type(exc).__name__)
        return {}
    finally:
        _IN_FLIGHT.release()


async def fetch(host: str, port: int, now: datetime) -> dict[str, MarketInput]:
    """Return available symbols with a continuous, prior-session-ending history."""
    if now.utcoffset() is None:
        return {}
    now = now.astimezone(ET)
    if not clock(4) <= now.time() < clock(9, 30) or not _close(now.date()):
        return {}
    return await asyncio.to_thread(_guarded, host, port, previous_session(now.date()), False, now)


async def fetch_closed(
    host: str, port: int, last: date, *, weekly: bool = False
) -> dict[str, MarketInput]:
    """Read through the caller's last completed ET trading day, without extended hours."""
    return await asyncio.to_thread(_guarded, host, port, last, weekly)
