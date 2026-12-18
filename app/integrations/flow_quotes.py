"""Quote-only OpenD feed for AXIS intraday research and its historical replay."""

from __future__ import annotations

import asyncio
import logging
import math
import re
import threading
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal, InvalidOperation
from time import monotonic
from typing import Any

from app.integrations.flow_spxw import comparison_codes, match_delta, weekly_listings
from app.integrations.massive_market_data import MarketDataProviderError, massive_option_ticker
from app.integrations.moomoo_market_data import _quote_time, moomoo_option_code
from app.services.flow_journal import FlowJournal
from app.services.flow_opening import previous_session
from app.services.flow_strategy import Bar, Signal
from app.services.flow_universe import (
    ACTIVE_ETFS,
    ACTIVE_SYMBOLS,
    live_symbols,
    ranked_stocks,
    valid_root,
)
from app.services.trading_calendar import ET, TradingCalendarService

# The historical parser also accepts retired tickers. Live reads are gated by live_symbols().
SYMBOLS = (*ACTIVE_SYMBOLS, "GLD")
# SPXW is a separate read-only comparison. It never joins the signal universe.
ETF_FUTURES = {"SPY": "MES / ES", "QQQ": "MNQ / NQ", "GLD": "MGC / GC"}
MAX_ENTRY_SPREAD = Decimal("0.08")
MAX_SNAPSHOT_AGE = timedelta(seconds=15)
_OPTION = re.compile(r"US\.([A-Z]+)(\d{6})([CP])([1-9]\d{0,7})")
_BAD_CONTRACT = re.compile(
    r"not listed|not exist|(?:invalid|unknown|illegal) (?:stock|code|symbol|security|contract)"
    r"|(?:stock|code|symbol|security|contract) (?:is )?(?:invalid|not found)"
    r"|代码(?:错误|有误|无效)|无效代码|不存在|無效代碼|代碼(?:錯誤|有誤|無效)",
    re.IGNORECASE,
)
_CONTRACT_SIZE = 100
_LOTTO_STRIKES = 3
_ENTRY_WINDOW = timedelta(seconds=26)
_RANKED_ENTRY_CAP = 12
logger = logging.getLogger(__name__)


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
    bid_size: int | None = None
    ask_size: int | None = None
    volume: int | None = None
    open_interest: int | None = None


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
        (symbol not in SYMBOLS and not valid_root(symbol))
        or side not in {"CALL", "PUT"}
        or not price.is_finite()
        or not 0 < price < 100_000
    ):
        raise ValueError("Invalid intraday option request")
    step = Decimal(1 if symbol in ETF_FUTURES else 5)
    strike = (price / step).to_integral_value(rounding=ROUND_HALF_UP) * step
    expiry = day + timedelta(days=(4 - day.weekday()) % 7 or 7)
    return moomoo_option_code(massive_option_ticker(symbol, expiry, strike, side))


def _budget_distance(symbol: str) -> Decimal:
    return Decimal("0.015") if symbol in ETF_FUTURES else Decimal("0.04")


def near_codes(
    symbol: str, side: str, spot: float, day: date, *, expiry: date | None = None
) -> tuple[str, ...]:
    """Near ATM only. A generated search key is never evidence of a listing."""
    symbol, side = symbol.strip().upper(), side.strip().upper()
    candidates = budget_codes(symbol, side, spot, day, expiry=expiry)
    if not candidates:
        return ()
    price = Decimal(str(spot))
    expiry = expiry or day + timedelta(days=(4 - day.weekday()) % 7 or 7)
    keys = [
        code
        for code in candidates
        if abs(Decimal(_OPTION.fullmatch(code)[4]) / 1000 - price) <= price / 100
    ]
    if symbol not in ETF_FUTURES and price < 200:
        up = side == "CALL"
        strike = price.to_integral_value(rounding=ROUND_CEILING if up else ROUND_FLOOR)
        while strike > 0 and abs(price - strike) <= price / 100:
            keys.append(moomoo_option_code(massive_option_ticker(symbol, expiry, strike, side)))
            strike += 1 if up else -1
    return tuple(dict.fromkeys(keys))


def commission(qty: int) -> Decimal:
    """Moomoo CA US option estimate per order, excluding third-party charges."""
    return max(Decimal("1"), Decimal("0.65") * qty) if qty else Decimal(0)


def entry_codes(
    symbol: str, side: str, spot: float, day: date, *, expiry: date | None = None
) -> tuple[str, ...]:
    """Keep the original search range and also check nearby whole-dollar strikes."""
    original = budget_codes(symbol, side, spot, day, expiry=expiry)
    extra = near_codes(symbol, side, spot, day, expiry=expiry)
    return tuple(dict.fromkeys(original + extra))


def lotto_codes(spot: float, side: str, day: date) -> tuple[str, ...]:
    """SPY same-day search keys only. No key establishes listing or liquidity."""
    if not isinstance(side, str) or type(day) is not date:
        return ()
    side = side.strip().upper()
    try:
        price = Decimal(str(spot))
    except InvalidOperation:
        return ()
    if side not in {"CALL", "PUT"} or not price.is_finite() or not 0 < price < 100_000:
        return ()
    up = side == "CALL"
    strike = price.to_integral_value(rounding=ROUND_CEILING if up else ROUND_FLOOR)
    codes = []
    for _ in range(_LOTTO_STRIKES):
        if not 0 < strike < 100_000:
            break
        codes.append(moomoo_option_code(massive_option_ticker("SPY", day, strike, side)))
        strike += 1 if up else -1
    return tuple(codes)


def entry_rank(
    spot: float,
    strike: float,
    price: float,
    minimum: Decimal,
    budget: Decimal | None,
    *,
    book: OptionQuote | None = None,
    signal: Signal | None = None,
    total: Decimal | None = None,
) -> float | None:
    """Prioritize budget fit and low friction. No book means a print-only replay."""
    unit = Decimal(str(price)) * _CONTRACT_SIZE
    if not unit.is_finite() or unit < 50 or minimum <= 0 or not 0 < spot < math.inf:
        return None
    distance = abs(Decimal(str(strike)) / Decimal(str(spot)) - 1)
    qty = math.ceil(minimum / unit)
    spent = qty * unit
    if budget is not None and spent > budget:
        return None
    fees = 2 * commission(qty)
    score = float(50 * distance + 100 * fees / spent + 10 * (spent - minimum) / minimum)
    if total and total > spent:
        gap = total - spent
        score += 3 * max(
            float((math.ceil(gap / c) * c - gap) / total)
            for c in (unit * Decimal("1.08"), unit * Decimal("1.15"))
        )
    if qty == 1:
        score += 0.75
    if book is None:
        return score
    if book.ask != price or book.strike != strike or not entry_spread_ok(book):
        return None
    if any(size is not None and size < qty for size in (book.bid_size, book.ask_size)):
        return None
    spread = Decimal(str(book.ask)) - Decimal(str(book.bid))
    relative = 2 * spread / (Decimal(str(book.ask)) + Decimal(str(book.bid)))
    if relative > Decimal("0.04"):
        return None
    score += 100 * float(relative)
    if book.delta is not None:
        if not 0.30 <= abs(book.delta) <= 0.60:
            return None
        score += abs(abs(book.delta) - 0.45) / 0.15
    else:
        score += 1
    costs = target_costs(signal, book) if signal else None
    if costs:
        move, decay = costs
        drag = spread + decay + fees / (qty * _CONTRACT_SIZE)
        if move < 3 * drag:
            return None
        score += float(drag / move)
    else:
        score += 1
    return score - sum(
        0.25 * math.log1p(min(n, 10000)) / math.log1p(10000)
        for n in (book.volume, book.open_interest)
        if n is not None and n > 0
    )


def budget_codes(
    symbol: str, side: str, spot: float, day: date, *, expiry: date | None = None
) -> tuple[str, ...]:
    """Near-to-far search keys only. A key never establishes that a contract is listed."""
    symbol, side = symbol.strip().upper(), side.strip().upper()
    if (symbol not in SYMBOLS and not valid_root(symbol)) or side not in {"CALL", "PUT"}:
        return ()
    try:
        price = Decimal(str(spot))
    except InvalidOperation:
        return ()
    if not price.is_finite() or not 0 < price < 100_000:
        return ()
    step = Decimal(1) if symbol in ETF_FUTURES else Decimal("2.5")
    direction = 1 if side == "CALL" else -1
    rounding = ROUND_CEILING if direction == 1 else ROUND_FLOOR
    strike = (price / step).to_integral_value(rounding=rounding) * step
    limit = price * _budget_distance(symbol)
    expiry = expiry or day + timedelta(days=(4 - day.weekday()) % 7 or 7)
    if not 1 <= (expiry - day).days <= 7:
        return ()
    codes = []
    while 0 < strike < 100_000 and abs(strike - price) <= limit and len(codes) < 32:
        codes.append(moomoo_option_code(massive_option_ticker(symbol, expiry, strike, side)))
        strike += direction * step
    return tuple(codes)


def selection_note(quote: OptionQuote) -> str:
    spread = 2 * (quote.ask - quote.bid) / (quote.ask + quote.bid)
    days = (quote.expiry - _local(quote.timestamp).date()).days
    parts = [f"距到期 {days} 天", f"价差 {spread:.1%}"]
    if quote.delta is not None:
        parts.append(f"Δ {quote.delta:+.2f}")
    if quote.bid_size is not None and quote.ask_size is not None:
        parts.append(f"买一/卖一 {quote.bid_size:,}/{quote.ask_size:,} 张")
    if quote.volume is not None:
        parts.append(f"成交 {quote.volume:,} 张")
    return " · ".join(parts)


def target_costs(signal: Signal, quote: OptionQuote) -> tuple[Decimal, Decimal] | None:
    """First-order screen only. Never report these estimates as observed changes."""
    delta, theta = quote.delta, quote.theta
    side = 1 if signal.direction == "CALL" else -1
    if (
        delta is None
        or not 0 < side * delta <= 1
        or theta is None
        or not math.isfinite(theta)
        or theta > 0
    ):
        return None
    move = abs(Decimal(str(signal.target)) - Decimal(str(signal.reference))) * abs(
        Decimal(str(delta))
    )
    decay = -Decimal(str(theta)) * min(15, signal.max_minutes) / (24 * 60)
    return move, decay


def _budget_rank(
    quote: OptionQuote,
    spot: float,
    budget: Decimal | None,
    minimum: Decimal,
    signal: Signal | None = None,
    total: Decimal | None = None,
) -> tuple[float, bool, float] | None:
    """Prefer executable size, low friction and small whole-contract overshoots."""
    unit = Decimal(str(quote.ask)) * _CONTRACT_SIZE
    initial = math.ceil(minimum / unit)
    premium = initial * unit
    if budget is not None and premium > budget:
        return None
    if quote.ask_size is not None and quote.ask_size < initial:
        return None
    spread = Decimal(str(quote.ask)) - Decimal(str(quote.bid))
    # Apply the hurdle before ranking, so an unsuitable top pick cannot hide a better one.
    costs = target_costs(signal, quote) if signal else None
    if costs is not None:
        move, decay = costs
        if move <= spread + decay:
            return None
        friction = float((spread + decay) / move)
    else:
        friction = 0.0
    relative_spread = float(
        2 * spread / (Decimal(str(quote.ask)) + Decimal(str(quote.bid))) / MAX_ENTRY_SPREAD
    )
    distance = abs(quote.strike / spot - 1) / float(_budget_distance(quote.symbol))
    excess = float((premium - minimum) / minimum)
    add_excess = 0.0
    if total is not None and total > premium:
        # Check the extremes of the add band for sizing only. Use the actual ask at trigger.
        gap = total - premium
        add_excess = max(
            float((math.ceil(gap / c) * c - gap) / total)
            for c in (unit * Decimal("1.08"), unit * Decimal("1.15"))
        )
    delta_gap = abs(abs(quote.delta) - 0.45) / 0.20 if quote.delta is not None else 1.0
    thin_bid = quote.bid_size is not None and quote.bid_size < initial
    activity = sum(
        math.log1p(min(v, 10000)) / math.log1p(10000)
        for v in (quote.volume, quote.open_interest)
        if v is not None
    )
    score = (
        10 * excess
        + 3 * add_excess
        + 3 * relative_spread
        + 2 * friction
        + 0.75 * distance
        + delta_gap
        + 0.75 * (initial == 1)
        + thin_bid
        - 0.25 * activity
    )
    if signal is not None and costs is None:
        score += 1.0
    return score, quote.delta is None, distance


def _budget_book_ok(code: str, quote: OptionQuote, now: datetime) -> bool:
    minute = now.replace(second=0, microsecond=0)
    received = quote.received_at or now
    delta = quote.delta
    return (
        quote.code == code
        and _parse_contract(code, now.date())
        == (quote.symbol, quote.expiry, quote.strike, quote.side)
        and quote.timestamp.tzinfo is not None
        and received.tzinfo is not None
        and minute <= quote.timestamp <= received < minute + _ENTRY_WINDOW
        and max(received, now) - quote.timestamp <= MAX_SNAPSHOT_AGE
        and quote.ask >= 0.50
        and entry_spread_ok(quote)
        and (delta is None or 0.25 <= (delta if quote.side == "CALL" else -delta) <= 0.65)
    )


def _local(value: datetime) -> datetime:
    return value.astimezone(ET) if value.tzinfo else value.replace(tzinfo=ET)


def _completed_bars(code: str, frame: Any, end: datetime, *, last_five: bool = False) -> list[Bar]:
    """OpenD labels US one-minute bars with the end time, including the forming bar."""
    opened = (
        end - timedelta(minutes=5) if last_five else datetime.combine(end.date(), time(9, 30), ET)
    )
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
    if not match or (match[1] not in SYMBOLS and not valid_root(match[1])):
        return None
    try:
        expiry = datetime.strptime(match[2], "%y%m%d").date()
    except ValueError:
        return None
    if not 1 <= (expiry - today).days <= 7:
        return None
    return match[1], expiry, int(match[4]) / 1000, "CALL" if match[3] == "C" else "PUT"


def _lotto_contract(code: str, today: date) -> tuple[str, date, float, str] | None:
    """Deliberately disjoint from the regular 1–7 DTE contract parser."""
    match = _OPTION.fullmatch(code) if isinstance(code, str) and code.isascii() else None
    if not match or match[1] != "SPY" or match[2] != today.strftime("%y%m%d"):
        return None
    if not match[4].endswith("000"):
        return None
    return "SPY", today, int(match[4]) / 1000, "CALL" if match[3] == "C" else "PUT"


def _optional_number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _quantity(value: Any) -> int | None:
    number = _optional_number(value)
    if number is None or number < 0 or not number.is_integer():
        return None
    return int(number)


def _valid_book(
    row: dict[str, Any], received: datetime, contract: tuple[str, date, float, str]
) -> tuple[float, float, datetime] | None:
    # update_time is the snapshot timestamp, not per-side tick time. Never substitute
    # the last trade or the client fetch time for an absent or stale two-sided quote.
    stamp = _quote_time(row.get("update_time"))
    if stamp is None or not timedelta(0) <= received - stamp <= MAX_SNAPSHOT_AGE:
        return None
    symbol, expiry, strike, side = contract
    try:
        bid, ask = float(row["bid_price"]), float(row["ask_price"])
        if (
            row.get("suspension")
            or not row.get("option_valid", True)
            or row.get("stock_owner", f"US.{symbol}") != f"US.{symbol}"
            or row.get("option_type", side) != side
            or str(row.get("strike_time", expiry))[:10] != expiry.isoformat()
            or float(row.get("option_strike_price", strike)) != strike
            or float(row.get("option_contract_size", _CONTRACT_SIZE)) != _CONTRACT_SIZE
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
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._host, self._port = host, port
        self._sdk, self._clock = sdk, clock or (lambda: datetime.now(ET))
        # SDK or clock injection indicates a fixture or replay. Never journal it by default.
        self.journal = FlowJournal() if sdk is None and clock is None else None
        self._calendar = TradingCalendarService()
        self._lock = threading.Lock()
        self._context: Any = None
        self._subscribed: set[str] = set()
        self._retry_sub: dict[str, float] = {}
        self._snapshots: deque[float] = deque()
        self._dates: dict[str, tuple[date, tuple[date, ...], float]] = {}
        self._spxw_listings: dict[date, tuple[float, dict]] = {}
        self.opening_enabled = False
        self.prior_bars: dict[str, list[Bar]] = {}
        self._prior_day: date | None = None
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
        self._subscribed.clear()
        self._retry_sub.clear()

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
            if self._prior_day != end.date():
                if self._prior_day is not None:
                    # Also covers a machine sleeping through the closing tick.
                    self._disconnect()
                    self._dates.clear()
                self._prior_day = end.date()
                self.prior_bars.clear()
            if end != self._bar_minute:
                self._bars.clear()
                self._bar_minute, self._retry_at = end, 0.0
            if not all(s in self._bars for s in live_symbols()) and monotonic() >= self._retry_at:
                self._retry_at = monotonic() + 5
                try:
                    self._fetch_missing(end)
                except Exception:
                    self._disconnect()
            return {symbol: list(bars) for symbol, bars in self._bars.items()}

    def _subscribe(self, group: list[str], tick: float) -> None:
        sdk = self._sdk
        status, detail = self._context.subscribe(
            [f"US.{s}" for s in group],
            [sdk.SubType.K_1M],
            subscribe_push=False,
            session=sdk.Session.RTH,
        )
        if status == sdk.RET_OK:
            self._subscribed.update(group)
            for s in group:
                self._retry_sub.pop(s, None)
            return
        if len(group) > 1 and _BAD_CONTRACT.search(str(detail)):
            # Isolate a delisted/rejected root. Never fan out on quota failures.
            mid = len(group) // 2
            self._subscribe(group[:mid], tick)
            self._subscribe(group[mid:], tick)
            return
        self._retry_sub.update(dict.fromkeys(group, tick + 60))
        logger.warning("event=flow_subscription_unavailable count=%d", len(group))

    async def hot_stocks(self, now: datetime) -> tuple[str, ...]:
        """Short-lived ranking connection, never waits on the tracking SDK lock."""
        if not self._calendar.is_market_open(_local(now)):
            return ()
        try:
            async with asyncio.timeout(2):
                return await asyncio.to_thread(self._rank_stocks, _local(now))
        except Exception as exc:
            logger.warning("event=flow_ranking_unavailable error_type=%s", type(exc).__name__)
            return ()

    def _rank_stocks(self, now: datetime) -> tuple[str, ...]:
        sdk = self._sdk
        if sdk is None:
            import moomoo as sdk
        sdk.SysConfig.enable_console_log(False)
        ctx = sdk.OpenQuoteContext(host=self._host, port=self._port)
        try:
            status, result = ctx.get_hot_list(
                sdk.Market.US,
                sort_field=sdk.HotListSortField.AVERAGE_HEAT,
                sort_dir=sdk.RankSortDir.DESCENDING,
                count=60,
                offset=0,
            )
            if status != sdk.RET_OK:
                return ()
            heat = result[1].to_dict("records")
            codes = list(
                dict.fromkeys(
                    code
                    for item in heat
                    if isinstance(code := item.get("security"), str)
                    and code.startswith("US.")
                    and valid_root(code[3:])
                    and code[3:] not in ACTIVE_SYMBOLS
                )
            )
            if not codes:
                return ()
            status, frame = ctx.get_stock_basicinfo(
                sdk.Market.US, sdk.SecurityType.STOCK, code_list=codes
            )
            if status != sdk.RET_OK:
                return ()
            securities = frame.to_dict("records")
            # US static data often reports suspension as N/A. Verify it on a
            # single fresh batch, without subscribing to the whole leader board.
            stocks = [
                row["code"]
                for row in securities
                if row.get("code") in codes
                and row.get("stock_type") == "STOCK"
                and row.get("delisting") is False
            ]
            if not stocks:
                return ()
            # Charge even the separate ranking connection to the common snapshot budget.
            if not self.reserve_background_snapshot():
                return ()
            status, snapshot = ctx.get_market_snapshot(stocks)
            if status != sdk.RET_OK:
                return ()
            fresh = set()
            for row in snapshot.to_dict("records"):
                stamp = _quote_time(row.get("update_time"))
                if (
                    not stamp
                    or stamp.date() != now.date()
                    or not -5 <= (now - stamp).total_seconds() <= 120
                ):
                    continue
                try:
                    if (
                        row["suspension"] is False
                        and 0 < float(row["last_price"]) < math.inf
                        and 0 < float(row["volume"]) < math.inf
                    ):
                        fresh.add(row["code"])
                except (ValueError, KeyError, TypeError):
                    continue
            return ranked_stocks(heat, [s for s in securities if s.get("code") in fresh])
        finally:
            ctx.close()

    def _fetch_missing(self, end: datetime) -> None:
        context = self._connect()
        sdk = self._sdk
        tick = monotonic()
        missing = [
            s
            for s in live_symbols()
            if s not in self._subscribed and self._retry_sub.get(s, 0) <= tick
        ]
        # A rejected ranked stock cannot invalidate the fixed subscriptions.
        for fixed in (True, False):
            group = [s for s in missing if (s in ACTIVE_SYMBOLS) == fixed]
            if group:
                try:
                    self._subscribe(group, tick)
                except Exception as exc:
                    if fixed and not self._subscribed:
                        raise
                    self._retry_sub.update(dict.fromkeys(group, tick + 60))
                    logger.warning(
                        "event=flow_subscription_failed error_type=%s", type(exc).__name__
                    )
        errors = 0
        for symbol in live_symbols():
            if symbol in self._bars or symbol not in self._subscribed:
                continue
            code = f"US.{symbol}"
            # One larger existing RTH read per ETF per session. No extra subscription
            # or history request. A gateway with shorter history can still serve today.
            extend = (
                self.opening_enabled and symbol in ACTIVE_ETFS and symbol not in self.prior_bars
            )
            try:
                status, frame = context.get_cur_kline(
                    code, 800 if extend else 390, sdk.KLType.K_1M, sdk.AuType.NONE
                )
                if extend and status != sdk.RET_OK:
                    self.prior_bars[symbol] = []
                    status, frame = context.get_cur_kline(
                        code, 390, sdk.KLType.K_1M, sdk.AuType.NONE
                    )
            except Exception:
                errors += 1
                continue
            if status != sdk.RET_OK:
                errors += 1
                continue
            if bars := _completed_bars(code, frame, end):
                self._bars[symbol] = bars
                if extend:
                    try:
                        prev = previous_session(end.date())
                        last = self._calendar.session_close(prev).astimezone(ET)
                        prior = _completed_bars(code, frame, last)
                        if not prior:
                            prior = _completed_bars(code, frame, last, last_five=True)
                        self.prior_bars[symbol] = prior
                    except Exception as exc:
                        self.prior_bars[symbol] = []
                        logger.warning("event=flow_prior_missing error_type=%s", type(exc).__name__)
        if self._subscribed and errors == len(self._subscribed):
            self._disconnect()

    def reserve_background_snapshot(self, *, timeout: float = 0) -> bool:
        """Charge a separate OpenD connection, leaving capacity for trade quotes."""
        if not self._lock.acquire(timeout=timeout):
            return False
        try:
            tick = monotonic()
            while self._snapshots and tick - self._snapshots[0] >= 30:
                self._snapshots.popleft()
            if len(self._snapshots) >= _RANKED_ENTRY_CAP:
                return False
            self._snapshots.append(tick)
            return True
        finally:
            self._lock.release()

    def ranked_entry_available(self, now: datetime) -> bool:
        if not self._lock.acquire(blocking=False):
            return False
        try:
            tick = monotonic()
            deadline = now.replace(second=0, microsecond=0) + _ENTRY_WINDOW
            return (
                _local(self._clock()) < deadline
                and sum(tick - t < 30 for t in self._snapshots) < _RANKED_ENTRY_CAP
            )
        finally:
            self._lock.release()

    async def expirations(self, symbol: str, now: datetime) -> tuple[date, ...]:
        """Cache confirmed non-0DTE listings per underlying, not market prices."""
        return await asyncio.to_thread(self._read_expirations, symbol, _local(now))

    def _read_expirations(self, symbol: str, now: datetime) -> tuple[date, ...]:
        with self._lock:
            if symbol not in live_symbols() or not self._calendar.is_market_open(now):
                return ()
            day = now.date()
            cached = self._dates.get(symbol)
            if cached and cached[0] == day and (cached[1] or monotonic() < cached[2]):
                return cached[1]
            dates = set()
            try:
                status, frame = self._connect().get_option_expiration_date(code=f"US.{symbol}")
                if status == self._sdk.RET_OK:
                    for item in frame["strike_time"]:
                        try:
                            expiry = date.fromisoformat(str(item)[:10])
                        except ValueError:
                            continue
                        if 1 <= (expiry - day).days <= 7:
                            dates.add(expiry)
            except Exception:
                # A matching fresh book is still mandatory on the fallback Friday.
                pass
            result = tuple(sorted(dates))
            self._dates[symbol] = (day, result, monotonic() + 300)
            return result

    async def select(
        self, symbol: str, side: str, spot: float, now: datetime
    ) -> OptionQuote | None:
        """Return the candidate's valid two-sided book, including wide spreads."""
        try:
            code = contract_code(symbol, side, spot, _local(now).date())
        except (ValueError, InvalidOperation, MarketDataProviderError):
            return None
        return (await self.quotes([code], now)).get(code)

    async def quotes(
        self, codes: list[str], now: datetime, *, ranked_entry: bool = False
    ) -> dict[str, OptionQuote]:
        return await asyncio.to_thread(
            self._read_quotes, list(codes), _local(now), ranked_entry=ranked_entry
        )

    async def lotto_quotes(self, codes: list[str], now: datetime) -> dict[str, OptionQuote]:
        return await asyncio.to_thread(self._read_quotes, list(codes), _local(now), lotto=True)

    async def spxw_reference(self, spy_code: str, now: datetime) -> dict | None:
        """Use the existing context at low priority. A missing mapping never blocks SPY."""
        try:
            async with asyncio.timeout(1.25):
                return await asyncio.to_thread(self._read_spxw, spy_code, _local(now))
        except Exception as exc:
            logger.warning("event=flow_spxw_unavailable error_type=%s", type(exc).__name__)
            return None

    def _read_spxw(self, spy_code: str, now: datetime) -> dict | None:
        match = (
            _OPTION.fullmatch(spy_code)
            if isinstance(spy_code, str) and spy_code.isascii()
            else None
        )
        if not match or match[1] != "SPY" or not self._calendar.is_market_open(now):
            return None
        expiry = datetime.strptime(match[2], "%y%m%d").date()
        if not 0 <= (expiry - now.date()).days <= 7 or not self._lock.acquire(blocking=False):
            return None
        try:
            tick = monotonic()
            if sum(tick - t < 30 for t in self._snapshots) >= 8:
                return None
            expires, listings = self._spxw_listings.get(expiry, (0, {}))
            if tick >= expires:
                day = expiry.isoformat()
                status, frame = self._connect().get_option_chain("US..SPX", start=day, end=day)
                if status != self._sdk.RET_OK:
                    self._spxw_listings[expiry] = (tick + 30, {})
                    return None
                listings = weekly_listings(frame.to_dict("records"), expiry)
                self._spxw_listings = {d: v for d, v in self._spxw_listings.items() if v[0] > tick}
                self._spxw_listings[expiry] = (tick + (600 if listings else 30), listings)
            side = "CALL" if match[3] == "C" else "PUT"
            strike = int(match[4]) / 1000
            codes = comparison_codes(listings, side, strike)
            if not codes or monotonic() - tick > 1:
                return None
            wanted = {code: listings[code] for code in codes}
            wanted[spy_code] = ("SPY", expiry, strike, side)
            books, seen = {}, set()
            for row, received in self._snapshot_rows(list(wanted), now, shadow=True):
                code = row["code"]
                if code in seen:
                    books.pop(code, None)
                    continue
                seen.add(code)
                spec = wanted[code]
                if not all(
                    k in row
                    for k in (
                        "stock_owner",
                        "option_type",
                        "option_strike_price",
                        "option_contract_size",
                        "strike_time",
                        "option_valid",
                        "bid_vol",
                        "ask_vol",
                    )
                ):
                    continue
                if book := _valid_book(row, received, spec):
                    books[code] = OptionQuote(
                        code, *book, *spec, delta=_optional_number(row.get("option_delta"))
                    )
            return match_delta(spy_code, books, _local(self._clock()), MAX_SNAPSHOT_AGE)
        finally:
            self._lock.release()

    async def sample_shadow(self, now: datetime) -> None:
        """One best-effort post-alert batch. Never retry or reconnect for research."""
        try:
            now = _local(now)
            if not self.journal:
                return
            await self.journal.restore(now)
            if not (codes := self.journal.due(now)):
                return
            async with asyncio.timeout(2):
                books = await asyncio.to_thread(self._read_quotes, codes, now, shadow=True)
            minute = now.replace(second=0, microsecond=0)
            current = [
                q
                for q in books.values()
                if minute <= q.timestamp <= q.received_at < minute + timedelta(minutes=1)
            ]
            self.journal.sample(now, codes, current)
        except Exception as exc:
            logger.warning("event=flow_shadow_sample_failed error_type=%s", type(exc).__name__)

    def _read_quotes(
        self,
        codes: list[str],
        now: datetime,
        *,
        shadow: bool = False,
        lotto: bool = False,
        ranked_entry: bool = False,
    ) -> dict[str, OptionQuote]:
        if not self._lock.acquire(blocking=not shadow):
            return {}
        try:
            if shadow and (
                self._context is None
                or _local(self._clock()).replace(second=0, microsecond=0)
                != now.replace(second=0, microsecond=0)
            ):
                return {}
            if not self._calendar.is_market_open(now):
                return {}
            parse = _lotto_contract if lotto else _parse_contract
            wanted = {
                code: info
                for code in codes
                if (info := parse(code, now.date())) and info[0] in live_symbols()
            }
            if not wanted or len(wanted) > (2 * _LOTTO_STRIKES if lotto else 400):
                return {}
            result: dict[str, OptionQuote] = {}
            seen: set[str] = set()
            try:
                for row, received in self._snapshot_rows(
                    list(wanted), now, shadow=shadow, ranked_entry=ranked_entry
                ):
                    code = row.get("code")
                    if not isinstance(code, str) or code not in wanted:
                        continue
                    if code in seen:
                        result.pop(code, None)
                        continue
                    seen.add(code)
                    if book := _valid_book(row, received, wanted[code]):
                        result[code] = OptionQuote(
                            code,
                            *book,
                            *wanted[code],
                            delta=_optional_number(row.get("option_delta")),
                            theta=_optional_number(row.get("option_theta")),
                            received_at=received,
                            bid_size=_quantity(row.get("bid_vol")),
                            ask_size=_quantity(row.get("ask_vol")),
                            volume=_quantity(row.get("volume")),
                            open_interest=_quantity(row.get("option_open_interest")),
                        )
            except Exception:
                if not shadow:
                    self._disconnect()
            # An earlier successful sub-batch may have expired while isolating a bad code.
            available = _local(self._clock())
            return {
                code: replace(book, received_at=available)
                for code, book in result.items()
                if timedelta(0) <= available - book.timestamp <= MAX_SNAPSHOT_AGE
                and (
                    not lotto
                    or (
                        book.bid_size
                        and book.ask_size
                        and book.timestamp >= now.replace(second=0, microsecond=0)
                        and available < now.replace(second=0, microsecond=0) + timedelta(minutes=1)
                    )
                )
            }
        finally:
            self._lock.release()

    def _snapshot_rows(
        self, codes: list[str], now: datetime, *, shadow: bool = False, ranked_entry: bool = False
    ) -> Iterator[tuple[dict[str, Any], datetime]]:
        """Isolate explicitly rejected contracts without retrying outages or rate limits."""
        pending = [codes]
        minute = now.replace(second=0, microsecond=0)
        deadline = minute + (_ENTRY_WINDOW if now.second < 26 else timedelta(minutes=1))
        # Eleven calls suffice to isolate one unnamed bad key among 32 candidates.
        # Do not consume the full rolling quota when an entire chain is unavailable.
        # Reserve quotes for held positions and the fixed list even on a burst of
        # breakouts. The lower ceiling only applies to discovering NEW ranked entries.
        cap = 8 if shadow else (_RANKED_ENTRY_CAP if ranked_entry else 20)
        for _ in range(3 if ranked_entry else 11):
            if not pending:
                return
            # Every retry consumes the same OpenD budget as the original request.
            tick = monotonic()
            while self._snapshots and tick - self._snapshots[0] >= 30:
                self._snapshots.popleft()
            if len(self._snapshots) >= cap or (ranked_entry and _local(self._clock()) >= deadline):
                return
            batch = pending.pop()
            self._snapshots.append(tick)
            status, frame = self._connect().get_market_snapshot(batch)
            received = _local(self._clock())
            if received.date() != now.date() or not self._calendar.is_market_open(received):
                return
            if status == self._sdk.RET_OK:
                for row in frame.to_dict("records"):
                    if row.get("code") in batch:
                        yield row, received
            elif shadow or not _BAD_CONTRACT.search(str(frame)):
                return
            elif len(batch) > 1:
                # Some OpenD versions identify the unlisted code; others reject
                # the whole batch. Bisect only the latter, nearest strikes first.
                valid = [code for code in batch if code not in str(frame)]
                if 0 < len(valid) < len(batch):
                    pending.append(valid)
                else:
                    mid = len(batch) // 2
                    pending.extend((batch[mid:], batch[:mid]))
            if received >= deadline:
                return


class PollQuotes:
    """Reuse an option book only across strategies in this one scheduler poll."""

    def __init__(self, source: FlowQuotes):
        self.source = source
        journal = getattr(source, "journal", None)
        self.journal = journal if isinstance(journal, FlowJournal) else None
        self._books: dict[tuple[datetime, str], OptionQuote | None] = {}
        self._lotto_books: dict[tuple[datetime, str], OptionQuote | None] = {}

    async def lotto_quotes(self, codes: list[str], now: datetime) -> dict[str, OptionQuote]:
        """Share one snapshot within this poll, without priming the normal option cache."""
        local = _local(now)
        wanted = {code: info for code in codes if (info := _lotto_contract(code, local.date()))}
        if not wanted or len(wanted) > 2 * _LOTTO_STRIKES:
            return {}
        missing = [code for code in wanted if (local, code) not in self._lotto_books]
        if missing:
            replies = await self.source.lotto_quotes(missing, local)
            for code in missing:
                self._lotto_books[local, code] = replies.get(code)
        return {
            code: book
            for code, identity in wanted.items()
            if (book := self._lotto_books[local, code]) is not None
            and book.code == code
            and (book.symbol, book.expiry, book.strike, book.side) == identity
        }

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

    async def select_budget(
        self,
        symbol: str,
        side: str,
        spot: float,
        now: datetime,
        *,
        budget: float | None,
        minimum: float = 300.0,
        signal: Signal | None = None,
        total_target: float | None = None,
        quality: bool = False,
        observed: list[OptionQuote] | None = None,
    ) -> OptionQuote | None:
        """A missing cap allows a conditional quote only with a positive minimum."""
        local = _local(now)
        if (
            symbol.strip().upper() not in live_symbols()
            or local.second >= 26
            or not 0 < minimum < math.inf
        ):
            return None
        if budget is not None and not max(minimum, 0.50 * _CONTRACT_SIZE) <= budget < math.inf:
            return None
        generate = entry_codes if quality else budget_codes
        codes = generate(symbol, side, spot, local.date())
        if not codes:
            return None
        if signal is not None:
            if (
                symbol not in ACTIVE_SYMBOLS
                and type(self.source) is FlowQuotes
                and not self.source.ranked_entry_available(local)
            ):
                return None
            dates = await self.source.expirations(symbol, local)
            listed = tuple(
                code
                for expiry in dates
                if isinstance(expiry, date)
                for code in generate(symbol, side, spot, local.date(), expiry=expiry)
            )
            codes = listed or codes
        books = await self.quotes(list(codes), now, ranked_entry=symbol not in ACTIVE_SYMBOLS)
        if observed is not None:
            observed.extend(books.values())
        total = Decimal(str(total_target)) if total_target is not None else None
        cap = Decimal(str(budget)) if budget is not None else None
        floor = Decimal(str(minimum))
        ranked = []
        for code, book in books.items():
            if _budget_book_ok(code, book, local):
                if quality:
                    rank = entry_rank(
                        spot,
                        book.strike,
                        book.ask,
                        floor,
                        cap,
                        book=book,
                        signal=signal,
                        total=total,
                    )
                else:
                    rank = _budget_rank(book, float(spot), cap, floor, signal, total)
                if rank is not None:
                    ranked.append((rank, book))
        return min(ranked, key=lambda item: item[0])[1] if ranked else None

    async def quotes(
        self, codes: list[str], now: datetime, *, ranked_entry: bool = False
    ) -> dict[str, OptionQuote]:
        missing = [code for code in dict.fromkeys(codes) if (now, code) not in self._books]
        if missing:
            if ranked_entry and type(self.source) is FlowQuotes:
                replies = await self.source.quotes(missing, now, ranked_entry=True)
            else:
                replies = await self.source.quotes(missing, now)
            for code in missing:
                self._books[now, code] = replies.get(code)
        return {code: book for code in codes if (book := self._books[now, code]) is not None}
