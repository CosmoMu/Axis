"""One read-only OpenD batch per SPY closing-estimate slot."""

from __future__ import annotations

import asyncio
import math
import threading
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from itertools import accumulate
from typing import Any

from app.integrations.gex_market_data import MoomooGexMarketDataProvider as OpenD
from app.market_intelligence.gex_explorer.engine import build_gex_snapshot
from app.market_intelligence.gex_explorer.models import GexOptionContract, GexSnapshot, OptionSide
from app.services.trading_calendar import ET, TradingCalendarService

_SYMBOL = "US.SPY"
_INTERVAL = timedelta(minutes=5)
_MAX_BAR_AGE = timedelta(seconds=90)
_MAX_PER_SIDE = 24  # 48 strikes + exact ATM, both legs, plus SPY = at most 99 codes.
_WINDOW = 0.025
_MIN_PER_SIDE = 2

type Pair = tuple[str, str]
type Row = dict[str, Any]


@dataclass(frozen=True, slots=True)
class _Batch:
    snapshot: GexSnapshot
    volumes: dict[str, tuple[int, int]]


class SpyCloseDataError(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _now() -> datetime:
    return datetime.now(ET)


def _cycle(slot: datetime) -> datetime:
    return slot.replace(minute=slot.minute // 5 * 5, second=0, microsecond=0)


def _positive(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _listing(rows: list[Row], day: date) -> dict[float, Pair]:
    """Keep only complete standard pairs explicitly listed for this session."""
    strikes: dict[float, dict[str, str]] = defaultdict(dict)
    for row in rows:
        strike = _positive(row.get("strike_price"))
        side = row.get("option_type")
        if (
            not strike
            or side not in ("CALL", "PUT")
            or row.get("stock_owner") != _SYMBOL
            or row.get("strike_time") != day.isoformat()
            or row.get("suspension") is not False
            or row.get("code") != f"{_SYMBOL}{day:%y%m%d}{side[0]}{round(strike * 1000)}"
        ):
            continue
        strikes[strike][side] = row["code"]
    return {k: (v["CALL"], v["PUT"]) for k, v in strikes.items() if len(v) == 2}


def _window(listing: dict[float, Pair], spot: float) -> dict[float, Pair]:
    strikes = sorted(k for k in listing if abs(k - spot) <= spot * _WINDOW)
    lower, upper = [k for k in strikes if k < spot], [k for k in strikes if k > spot]
    count = min(len(lower), len(upper), _MAX_PER_SIDE)
    if count < _MIN_PER_SIDE:
        raise SpyCloseDataError("SPY_0DTE_CHAIN_INSUFFICIENT")
    return {k: listing[k] for k in strikes if lower[-count] <= k <= upper[count - 1]}


def _fresh(row: Row, now: datetime, seconds: int) -> bool:
    stamp = OpenD._timestamp(row.get("update_time"))
    return stamp is not None and -2 <= (now - stamp).total_seconds() <= seconds


def _active(row: Row, now: datetime) -> bool:
    """Require a recent quote and evidence of actual trades in the ATM core."""
    return (
        _positive(row.get("volume")) is not None
        and _positive(row.get("last_price")) is not None
        and _fresh(row, now, 90)
    )


def _day_volume(row: Row) -> int | None:
    value = row.get("volume")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    return int(value) if value >= 0 else None


def _contract(
    row: Row, day: date, strike: float, side: OptionSide, now: datetime
) -> GexOptionContract | None:
    oi = _positive(row.get("option_open_interest"))
    gamma = _positive(row.get("option_gamma"))
    if (
        oi is None
        or not oi.is_integer()
        or gamma is None
        or row.get("option_valid") is not True
        or row.get("suspension") is not False
        or row.get("stock_owner") != _SYMBOL
        or row.get("strike_time") != day.isoformat()
        or row.get("option_type") != side.value
        or row.get("option_strike_price") != strike
        or row.get("option_contract_size") != 100
        or not _fresh(row, now, 300)
    ):
        return None
    return GexOptionContract(row["code"], day, strike, side, int(oi), gamma)


def _snapshot(
    slot: datetime, spot: float, pairs: dict[float, Pair], rows: list[Row], now: datetime
) -> _Batch:
    quotes = {row.get("code"): row for row in rows}
    stock = quotes.get(_SYMBOL, {})
    last = _positive(stock.get("last_price"))
    if (
        not last
        or stock.get("suspension") is not False
        or not _fresh(stock, now, 15)
        or now - slot > _MAX_BAR_AGE
        or _cycle(now) != _cycle(slot)
        or abs(last - spot) > spot * _WINDOW
    ):
        raise SpyCloseDataError("SPY_SPOT_STALE_OR_INVALID")

    # A missing leg is unknown. Omitting its pair avoids a fictitious signed imbalance.
    contracts = []
    volumes: dict[str, tuple[int, int]] = {}
    valid = set()
    fresh = set()
    for strike, (call_code, put_code) in pairs.items():
        call = quotes.get(call_code, {})
        put = quotes.get(put_code, {})
        c = _contract(call, slot.date(), strike, OptionSide.CALL, now)
        p = _contract(put, slot.date(), strike, OptionSide.PUT, now)
        if c and p:
            contracts.extend((c, p))
            valid.add(strike)
            call_volume, put_volume = _day_volume(call), _day_volume(put)
            if call_volume is not None and put_volume is not None:
                volumes[format(strike, "g")] = (call_volume, put_volume)
            if _active(call, now) and _active(put, now):
                fresh.add(strike)
    core = sorted(pairs, key=lambda strike: abs(strike - spot))[:3]
    if (
        sum(k < spot for k in valid) < _MIN_PER_SIDE
        or sum(k > spot for k in valid) < _MIN_PER_SIDE
        or core[0] not in fresh
        or len(fresh.intersection(core)) < 2
    ):
        raise SpyCloseDataError("SPY_0DTE_COVERAGE_INSUFFICIENT")

    gex = build_gex_snapshot("SPY", spot, tuple(contracts), slot, exposure_basis="open_interest")
    if not math.isfinite(gex.total_abs_gex) or gex.total_abs_gex <= 0:
        raise SpyCloseDataError("SPY_0DTE_EXPOSURE_INVALID")
    # The general explorer falls back to the smallest absolute cumulative value.
    # A closing estimate should only show a flip if there was a sign change.
    cumulative = list(accumulate(point.net_gex for point in gex.by_strike))
    if not min(cumulative) < 0 < max(cumulative):
        gex = replace(
            gex,
            zero_gamma=None,
            current_bias="中性",
            analysis_zh=(
                gex.analysis_zh[0],
                "当前样本未出现累计净 GEX 符号切换。",
                gex.analysis_zh[2],
            ),
        )
    return _Batch(replace(gex, skipped_contracts=2 * len(pairs) - len(contracts)), volumes)


class SpyCloseQuotes:
    """Use the validated bar close as model spot, never an unrelated intrabar print."""

    def __init__(
        self, host: str, port: int, *, reserve_snapshot: Callable[[], bool] | None = None
    ) -> None:
        self.host = host
        self.port = port
        self._reserve_snapshot = reserve_snapshot
        self._guard = threading.Lock()
        self._day: date | None = None
        self._pairs: dict[float, Pair] = {}
        self._attempt: datetime | None = None
        self._cached: _Batch | None = None

    def volumes(self, snapshot: GexSnapshot) -> dict[str, list[int]]:
        """Return cumulative CALL/PUT volumes from this exact current-cycle read."""
        batch = self._cached
        if (
            batch is None
            or batch.snapshot is not snapshot
            or _cycle(snapshot.timestamp_et) != _cycle(_now())
        ):
            return {}
        return {key: list(pair) for key, pair in batch.volumes.items()}

    async def fetch(self, slot: datetime, spot: float) -> GexSnapshot:
        return await asyncio.to_thread(self._fetch, slot, spot)

    def _fetch(self, slot: datetime, spot: float) -> GexSnapshot:
        # A cancelled asyncio waiter cannot stop an SDK call. Guard the worker itself.
        if not self._guard.acquire(blocking=False):
            raise SpyCloseDataError("SPY_0DTE_BUSY")
        try:
            if slot.tzinfo is None or not _positive(spot):
                raise SpyCloseDataError("SPY_INPUT_INVALID")
            slot = slot.astimezone(ET)
            cycle = _cycle(slot)
            now = _now()
            calendar = TradingCalendarService()
            if (
                slot.second
                or slot.microsecond
                or cycle != _cycle(now)
                or not slot <= now <= slot + _MAX_BAR_AGE
                or not calendar.is_market_open(cycle - _INTERVAL)
                or now >= calendar.session_close(slot.date())
            ):
                raise SpyCloseDataError("SPY_SLOT_INVALID")
            if self._attempt == cycle:
                cached = self._cached.snapshot if self._cached else None
                if cached and cached.timestamp_et == slot and cached.spot == spot:
                    return cached
                raise SpyCloseDataError("SPY_SLOT_ALREADY_ATTEMPTED")
            self._attempt, self._cached = cycle, None
            self._cached = self._read(slot, spot)
            return self._cached.snapshot
        except SpyCloseDataError:
            raise
        except Exception:
            raise SpyCloseDataError("SPY_OPEND_UNAVAILABLE") from None
        finally:
            self._guard.release()

    def _read(self, slot: datetime, spot: float) -> _Batch:
        from moomoo import RET_OK, OpenQuoteContext, SysConfig

        SysConfig.enable_console_log(False)
        context = OpenQuoteContext(host=self.host, port=self.port)
        try:
            day = slot.date()
            if day != self._day:
                status, chain = OpenD._get_option_chain(context, _SYMBOL, day, day)
                if status != RET_OK:
                    raise SpyCloseDataError("SPY_0DTE_CHAIN_UNAVAILABLE")
                listing = _listing(chain.to_dict("records"), day)
                pairs = _window(listing, spot)
                self._day, self._pairs = day, listing
            else:
                pairs = _window(self._pairs, spot)
            codes = [_SYMBOL, *(code for pair in pairs.values() for code in pair)]
            if self._reserve_snapshot is not None and not self._reserve_snapshot():
                raise SpyCloseDataError("SPY_0DTE_SNAPSHOT_BUDGET")
            status, frame = context.get_market_snapshot(codes)
            if status != RET_OK:
                raise SpyCloseDataError("SPY_0DTE_QUOTES_UNAVAILABLE")
            return _snapshot(slot, spot, pairs, frame.to_dict("records"), _now())
        finally:
            context.close()
