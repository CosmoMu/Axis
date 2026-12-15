"""Quote-only OpenD feed for AXIS intraday research and its historical replay."""

from __future__ import annotations

import asyncio
import math
import re
import threading
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from time import monotonic
from typing import Any

from app.integrations.massive_market_data import MarketDataProviderError, massive_option_ticker
from app.integrations.moomoo_market_data import _quote_time, moomoo_option_code
from app.services.flow_strategy import Bar
from app.services.trading_calendar import ET, TradingCalendarService

SYMBOLS = ("SPY", "QQQ", "NVDA", "AMD", "TSLA", "AAPL", "MSFT", "GLD")
# Display references only. OpenD requests are restricted to SYMBOLS and their options.
ETF_FUTURES = {"SPY": "MES / ES", "QQQ": "MNQ / NQ", "GLD": "MGC / GC"}
MAX_ENTRY_SPREAD = Decimal("0.08")
MAX_SNAPSHOT_AGE = timedelta(seconds=15)
_OPTION = re.compile(r"US\.([A-Z]+)(\d{6})([CP])([1-9]\d{0,7})")


@dataclass(frozen=True, slots=True)
class OptionQuote:
    code: str
    bid: float
    ask: float
    timestamp: datetime
    symbol: str
    expiry: date
    strike: float
    side: str
    delta: float | None = None
    theta: float | None = None
    received_at: datetime | None = field(default=None, compare=False)


def entry_spread_ok(quote: OptionQuote) -> bool:
    """Apply the inclusive midpoint spread limit only when considering an entry."""
    if not 0 < quote.bid <= quote.ask < math.inf:
        return False
    bid, ask = Decimal(str(quote.bid)), Decimal(str(quote.ask))
    return ask - bid <= MAX_ENTRY_SPREAD * (ask + bid) / 2


def contract_code(symbol: str, side: str, spot: float, day: date) -> str:
    """One deterministic candidate. Only a matching OpenD response confirms listing."""
    symbol, side = symbol.strip().upper(), side.strip().upper()
    price = Decimal(str(spot))
    if (
        symbol not in SYMBOLS
        or side not in {"CALL", "PUT"}
        or not price.is_finite()
        or not 0 < price < 100_000
    ):
        raise ValueError("Invalid intraday option request")
    step = Decimal(1 if symbol in ETF_FUTURES else 5)
    strike = (price / step).to_integral_value(rounding=ROUND_HALF_UP) * step
    expiry = day + timedelta(days=(4 - day.weekday()) % 7 or 7)
    return moomoo_option_code(massive_option_ticker(symbol, expiry, strike, side))


def _local(value: datetime) -> datetime:
    return value.astimezone(ET) if value.tzinfo else value.replace(tzinfo=ET)


def _completed_bars(code: str, frame: Any, end: datetime) -> list[Bar]:
    """OpenD labels US one-minute bars with the end time, including the forming bar."""
    opened = datetime.combine(end.date(), time(9, 30), ET)
    expected = int((end - opened).total_seconds() // 60)
    bars: list[Bar] = []
    try:
        for row in frame.itertuples(index=False):
            stamp = _local(datetime.fromisoformat(row.time_key))
            if stamp <= opened or stamp > end:
                continue
            prices = (row.open, row.high, row.low, row.close)
            if (
                row.code != code
                or stamp != opened + timedelta(minutes=len(bars) + 1)
                or not math.isfinite(row.volume)
                or row.volume < 0
                or not all(math.isfinite(v) and 0 < row.low <= v <= row.high for v in prices)
            ):
                return []
            bars.append(Bar(stamp, *prices, row.volume))
    except (AttributeError, TypeError, ValueError, OverflowError):
        return []
    return bars if len(bars) == expected else []


def _parse_contract(code: str, today: date) -> tuple[str, date, float, str] | None:
    match = _OPTION.fullmatch(code)
    if not match or match[1] not in SYMBOLS:
        return None
    try:
        expiry = datetime.strptime(match[2], "%y%m%d").date()
    except ValueError:
        return None
    if expiry < today or expiry.weekday() != 4 or (expiry - today).days > 7:
        return None
    return match[1], expiry, int(match[4]) / 1000, "CALL" if match[3] == "C" else "PUT"


def _optional_greek(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _valid_book(row: dict[str, Any], received: datetime) -> tuple[float, float, datetime] | None:
    # update_time is the snapshot timestamp, not per-side tick time. Never substitute
    # the last trade or the client fetch time for an absent or stale two-sided quote.
    stamp = _quote_time(row.get("update_time"))
    if stamp is None or not timedelta(0) <= received - stamp <= MAX_SNAPSHOT_AGE:
        return None
    try:
        bid, ask = float(row["bid_price"]), float(row["ask_price"])
        if (
            row.get("suspension")
            or not row.get("option_valid", True)
            or not 0 < bid <= ask < math.inf
            or any(not 0 < float(row[k]) < math.inf for k in ("bid_vol", "ask_vol") if k in row)
        ):
            return None
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    return bid, ask, stamp


class FlowQuotes:
    """One dedicated quote connection. Serialize SDK calls even on async cancellation."""

    def __init__(
        self,
        host: str,
        port: int,
        *,
        sdk: Any = None,
        clock: Callable[[], datetime] = lambda: datetime.now(ET),
    ) -> None:
        self._host, self._port = host, port
        self._sdk, self._clock = sdk, clock
        self._calendar = TradingCalendarService()
        self._lock = threading.Lock()
        self._context: Any = None
        self._subscribed = False
        self._snapshots: deque[float] = deque()
        self._bar_minute: datetime | None = None
        self._bars: dict[str, list[Bar]] = {}
        self._retry_at = 0.0

    def _connect(self) -> Any:
        if self._context is None:
            if self._sdk is None:
                import moomoo

                self._sdk = moomoo
            self._sdk.SysConfig.enable_console_log(False)
            self._context = self._sdk.OpenQuoteContext(host=self._host, port=self._port)
        return self._context

    def _disconnect(self) -> None:
        if self._context is not None:
            with suppress(Exception):
                self._context.close()
        self._context = None
        self._subscribed = False

    async def close(self) -> None:
        await asyncio.to_thread(self._close)

    def _close(self) -> None:
        with self._lock:
            self._disconnect()
            self._bars.clear()
            self._retry_at = 0.0

    async def bars(self, now: datetime) -> dict[str, list[Bar]]:
        return await asyncio.to_thread(self._read_bars, _local(now))

    def _read_bars(self, now: datetime) -> dict[str, list[Bar]]:
        with self._lock:
            end = now.replace(second=0, microsecond=0)
            if not self._calendar.is_market_open(end) or end.time() <= time(9, 30):
                return {}
            if end != self._bar_minute:
                self._bars.clear()
                self._bar_minute, self._retry_at = end, 0.0
            if len(self._bars) < len(SYMBOLS) and monotonic() >= self._retry_at:
                self._retry_at = monotonic() + 5
                try:
                    self._fetch_missing(end)
                except Exception:
                    self._disconnect()
            return {symbol: list(bars) for symbol, bars in self._bars.items()}

    def _fetch_missing(self, end: datetime) -> None:
        context = self._connect()
        sdk = self._sdk
        if not self._subscribed:
            status, _ = context.subscribe(
                [f"US.{s}" for s in SYMBOLS],
                [sdk.SubType.K_1M],
                subscribe_push=False,
                session=sdk.Session.RTH,
            )
            if status != sdk.RET_OK:
                self._disconnect()
                return
            self._subscribed = True
        errors = 0
        for symbol in SYMBOLS:
            if symbol in self._bars:
                continue
            code = f"US.{symbol}"
            status, frame = context.get_cur_kline(code, 390, sdk.KLType.K_1M, sdk.AuType.NONE)
            if status != sdk.RET_OK:
                errors += 1
                continue
            if bars := _completed_bars(code, frame, end):
                self._bars[symbol] = bars
        if errors == len(SYMBOLS):
            self._disconnect()

    async def select(
        self, symbol: str, side: str, spot: float, now: datetime
    ) -> OptionQuote | None:
        """Return the candidate's valid two-sided book, including wide spreads."""
        try:
            code = contract_code(symbol, side, spot, _local(now).date())
        except (ValueError, InvalidOperation, MarketDataProviderError):
            return None
        return (await self.quotes([code], now)).get(code)

    async def quotes(self, codes: list[str], now: datetime) -> dict[str, OptionQuote]:
        return await asyncio.to_thread(self._read_quotes, list(codes), _local(now))

    def _read_quotes(self, codes: list[str], now: datetime) -> dict[str, OptionQuote]:
        with self._lock:
            if not self._calendar.is_market_open(now):
                return {}
            wanted = {code: info for code in codes if (info := _parse_contract(code, now.date()))}
            # Keep spare room for other AXIS services sharing this OpenD account.
            tick = monotonic()
            while self._snapshots and tick - self._snapshots[0] >= 30:
                self._snapshots.popleft()
            if not wanted or len(wanted) > 400 or len(self._snapshots) >= 20:
                return {}
            self._snapshots.append(tick)
            try:
                status, frame = self._connect().get_market_snapshot(list(wanted))
                received = _local(self._clock())
                if (
                    status != self._sdk.RET_OK
                    or received.date() != now.date()
                    or not self._calendar.is_market_open(received)
                ):
                    return {}
                result: dict[str, OptionQuote] = {}
                seen: set[str] = set()
                for row in frame.to_dict("records"):
                    code = row.get("code")
                    if code not in wanted:
                        continue
                    if code in seen:
                        result.pop(code, None)
                        continue
                    seen.add(code)
                    if book := _valid_book(row, received):
                        result[code] = OptionQuote(
                            code,
                            *book,
                            *wanted[code],
                            delta=_optional_greek(row.get("option_delta")),
                            theta=_optional_greek(row.get("option_theta")),
                            received_at=received,
                        )
                return result
            except Exception:
                self._disconnect()
                return {}


class PollQuotes:
    """Reuse an option book only across strategies in this one scheduler poll."""

    def __init__(self, source: FlowQuotes):
        self.source = source
        self._books: dict[tuple[datetime, str], OptionQuote | None] = {}

    async def select(
        self, symbol: str, side: str, spot: float, now: datetime
    ) -> OptionQuote | None:
        try:
            code = contract_code(symbol, side, spot, _local(now).date())
        except (ValueError, InvalidOperation, MarketDataProviderError):
            return None
        key = now, code
        if key not in self._books:
            self._books[key] = await self.source.select(symbol, side, spot, now)
        return self._books[key]

    async def quotes(self, codes: list[str], now: datetime) -> dict[str, OptionQuote]:
        missing = [code for code in dict.fromkeys(codes) if (now, code) not in self._books]
        if missing:
            replies = await self.source.quotes(missing, now)
            for code in missing:
                self._books[now, code] = replies.get(code)
        return {code: book for code in codes if (book := self._books[now, code]) is not None}
