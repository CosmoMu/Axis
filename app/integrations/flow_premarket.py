"""Read-only, unadjusted Moomoo history for the private premarket plan."""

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
_CODES = {"SPY": "US.SPY", "QQQ": "US.QQQ", "SPX": "US..SPX"}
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
            max_count=1000 if minute else 40,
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
        if code != "US..SPX" and _positive(row.get("volume")) is None:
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


def _symbol(context: Any, code: str, days: list[date], now: datetime) -> MarketInput | None:
    daily = _history(context, code, days[-1], days[0])
    bars = []
    for day in days:  # newest first, no jumping over a missing session
        item = daily.get(f"{day} 00:00:00")
        if item is None:
            break
        bars.append(DailyBar(day, *item))
    if len(bars) < 5:
        return None
    history = tuple(reversed(bars))
    if code != "US..SPX":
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


def _read(host: str, port: int, now: datetime) -> dict[str, MarketInput]:
    from moomoo import RET_OK, OpenQuoteContext, SysConfig

    days = []
    day = now.date()
    for _ in range(20):
        day = previous_session(day)
        days.append(day)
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
            data = _symbol(context, code, days, now)
            if data:
                result[symbol] = data
        return result
    finally:
        with suppress(Exception):
            context.close()


def _guarded(host: str, port: int, now: datetime) -> dict[str, MarketInput]:
    # Cancelling the asyncio caller does not stop a running SDK call.
    if not _IN_FLIGHT.acquire(blocking=False):
        return {}
    try:
        return _read(host, port, now)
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
    return await asyncio.to_thread(_guarded, host, port, now)
