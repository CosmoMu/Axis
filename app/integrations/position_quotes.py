"""Quote-only OpenD reads for the private account mirror."""

from __future__ import annotations

import re
from contextlib import suppress
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from itertools import batched
from threading import Event

from app.integrations.flow_quotes import (
    _OPTION,
    MAX_SNAPSHOT_AGE,
    _completed_bars,
    _valid_book,
)
from app.integrations.moomoo_market_data import (
    MarketDataError,
    MoomooOptionOrderBookProvider,
    _decimal,
    _moomoo_underlying_code,
    _quote_time,
)
from app.services.flow_strategy import Bar
from app.services.trading_calendar import ET

SPXW_REFERENCE = "US.SPY"


@dataclass(frozen=True, slots=True)
class PositionQuote:
    spot: Decimal | None = None
    bid: Decimal | None = None
    bars: tuple[Bar, ...] = ()


def _refresh_books(sdk, context, rows: dict[str, dict]) -> None:
    """Lagging prints share one subscription and a single two-second wait, not one per leg."""
    ready = Event()
    quotes = {}

    class Handler(sdk.OrderBookHandlerBase):
        def on_recv_rsp(self, rsp_pb):
            status, payload = super().on_recv_rsp(rsp_pb)
            if status == sdk.RET_OK:
                parsed = MoomooOptionOrderBookProvider._normalize_order_book_payload(payload)
                if parsed and parsed[0] in rows:
                    code, bid, ask, _ = parsed
                    stamp = _quote_time(payload.get("svr_recv_time_bid"))
                    now = datetime.now(ET)
                    if (
                        stamp
                        and timedelta(0) <= now - stamp <= MAX_SNAPSHOT_AGE
                        and bid <= ask
                        and all(
                            len(payload[k][0]) > 1 and _decimal(payload[k][0][1])
                            for k in ("Bid", "Ask")
                        )
                    ):
                        quotes[code] = dict(
                            bid_price=bid,
                            ask_price=ask,
                            update_time=payload["svr_recv_time_bid"],
                            bid_vol=payload["Bid"][0][1],
                            ask_vol=payload["Ask"][0][1],
                        )
                        if len(quotes) == len(rows):
                            ready.set()
            return status, payload

    context.set_handler(Handler())
    status, _ = context.subscribe(list(rows), [sdk.SubType.ORDER_BOOK], subscribe_push=True)
    if status == sdk.RET_OK:
        ready.wait(2)
        for code, quote in quotes.copy().items():
            rows[code].update(quote)


def _groups(codes: tuple[str, ...], size: int):
    # OPRA and the index itself can have different entitlements. Never let a denied
    # native index request suppress option premiums or unrelated stocks.
    yield from batched((code for code in codes if code != "US..SPX"), size)
    if "US..SPX" in codes:
        yield ("US..SPX",)


def _candles(sdk, context, roots: tuple[str, ...], end: datetime) -> dict[str, tuple[Bar, ...]]:
    result = {}
    for batch in _groups(roots, 100):
        try:
            status, _ = context.subscribe(
                list(batch), [sdk.SubType.K_1M], subscribe_push=False, session=sdk.Session.RTH
            )
        except Exception:
            continue
        if status != sdk.RET_OK:
            continue
        for root in batch:
            try:
                status, frame = context.get_cur_kline(root, 395, sdk.KLType.K_1M, sdk.AuType.NONE)
            except Exception:
                continue
            if status == sdk.RET_OK:
                result[root] = tuple(
                    _completed_bars(root, frame, end)
                    or _completed_bars(root, frame, end, last_five=True)
                )
    return result


def _rows(sdk, context, codes: tuple[str, ...]) -> dict[str, dict]:
    rows = {}
    for batch in _groups(codes, 400):
        # An unavailable ETF can invalidate an entire mixed request. Retry once
        # without the proxy so that SPXW premium crossings stay independent.
        requests = [batch]
        if SPXW_REFERENCE in batch and any(c.startswith("US.SPXW") for c in batch):
            requests.append(tuple(c for c in batch if c != SPXW_REFERENCE))
        for request in requests:
            try:
                status, frame = context.get_market_snapshot(list(request))
                if status == sdk.RET_OK:
                    records = frame.to_dict("records")
                    break
            except Exception:
                continue
        else:
            continue
        for row in records:
            code = row.get("code")
            if code in request:
                # Duplicate quotes are ambiguous; do not choose by response order.
                rows[code] = row if code not in rows else {}
    stale = {}
    now = datetime.now(ET)
    for code, row in rows.items():
        if row.get("option_valid") and _OPTION.fullmatch(code):
            stamp = _quote_time(row.get("update_time"))
            if stamp and now - stamp > MAX_SNAPSHOT_AGE:
                stale[code] = row
    if stale:
        with suppress(Exception):
            _refresh_books(sdk, context, stale)
    return rows


def _stock(row: dict, received: datetime) -> tuple[Decimal | None, Decimal | None]:
    stamp = _quote_time(row.get("update_time"))
    if (
        row.get("suspension")
        or stamp is None
        or not timedelta(0) <= received - stamp <= MAX_SNAPSHOT_AGE
    ):
        return None, None
    bid, ask = _decimal(row.get("bid_price")), _decimal(row.get("ask_price"))
    if not (
        bid and ask and bid <= ask and _decimal(row.get("bid_vol")) and _decimal(row.get("ask_vol"))
    ):
        bid = None
    return _decimal(row.get("last_price")), bid


def read_positions(
    host: str,
    port: int,
    codes: tuple[str, ...],
    bar_codes: tuple[str, ...],
    end: datetime,
    *,
    spxw_proxy: bool = True,
) -> dict[str, PositionQuote]:
    """One quote context per poll. Candles are today's prefix or the last complete 5m.

    Each result is keyed by the original instrument code. The underlying spot,
    completed candles and the instrument's own bid are independent observations.
    Only the automatic SPXW watch uses SPY candles. Always verify the original
    index contract against its actual owner, expiry, side, strike and multiplier.
    """
    if end.tzinfo is None:
        raise ValueError("Expected an aware close time")
    now = datetime.now(ET)
    end = end.astimezone(ET)
    roots = {}
    contracts: dict[str, tuple[str, date, float, str]] = {}
    for code in dict.fromkeys(codes):
        if match := _OPTION.fullmatch(code):
            try:
                expiry = datetime.strptime(match[2], "%y%m%d").date()
            except ValueError:
                continue
            if expiry < now.date():
                continue
            root = _moomoo_underlying_code(match[1])
            side = "CALL" if match[3] == "C" else "PUT"
            contracts[code] = (root.removeprefix("US."), expiry, int(match[4]) / 1000, side)
            roots[code] = SPXW_REFERENCE if spxw_proxy and match[1] == "SPXW" else root
        elif code == "US..SPX" or re.fullmatch(r"US\.[A-Z][A-Z0-9.-]{0,9}", code):
            roots[code] = _moomoo_underlying_code(code)
    if not roots:
        return {}

    import moomoo as sdk

    sdk.SysConfig.enable_console_log(False)
    context = sdk.OpenQuoteContext(host=host, port=port)
    bars = {}
    try:
        if time(9, 35) <= end.time() <= time(16) and end == now.replace(
            minute=now.minute // 5 * 5, second=0, microsecond=0
        ):
            wanted = tuple(dict.fromkeys(roots[c] for c in bar_codes if c in roots))
            bars = _candles(sdk, context, wanted, end)
        rows = _rows(sdk, context, tuple(dict.fromkeys((*roots.values(), *contracts))))
    finally:
        with suppress(Exception):
            context.close()

    received = datetime.now(ET)
    if received - end >= timedelta(minutes=5) or received < end:
        bars.clear()
    result = {}
    for code, root in roots.items():
        stock = rows.get(root, {})
        spot, bid = _stock(stock, received)
        if code in contracts:
            book = _valid_book(rows.get(code, {}), received, contracts[code])
            bid = Decimal(str(book[0])) if book else None
        elif root == "US..SPX":
            bid = None
        candles = bars.get(root, ()) if code in bar_codes and not stock.get("suspension") else ()
        result[code] = PositionQuote(spot, bid, candles)
    return result


def read_quote(
    host: str, port: int, code: str, end: datetime | None
) -> tuple[Decimal, Decimal | None, Decimal | None]:
    """Compatibility interface for a manually armed single-call watch."""
    match = _OPTION.fullmatch(code)
    if not match or match[3] != "C":
        raise ValueError("Expected one US call")
    if datetime.strptime(match[2], "%y%m%d").date() < datetime.now(ET).date():
        raise MarketDataError("OPTION_EXPIRED")
    # A manually configured legacy watch has explicit levels in its original units.
    quote = read_positions(
        host, port, (code,), (code,) if end else (), end or datetime.now(ET), spxw_proxy=False
    )[code]
    if quote.spot is None:
        if quote.bid is None:
            raise MarketDataError("MARKET_SNAPSHOT_UNAVAILABLE")
        raise MarketDataError("POSITION_SPOT_UNAVAILABLE")
    close = Decimal(str(quote.bars[-1].close)) if quote.bars else None
    return quote.spot, quote.bid, close
