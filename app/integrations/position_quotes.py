"""Quote-only OpenD reads for a privately watched long call."""

from __future__ import annotations

from contextlib import suppress
from datetime import datetime, time, timedelta
from decimal import Decimal
from threading import Event

from app.integrations.flow_quotes import (
    _OPTION,
    MAX_SNAPSHOT_AGE,
    _completed_bars,
    _valid_book,
)
from app.integrations.moomoo_market_data import (
    MarketDataError,
    MoomooMarketDataClient,
    _decimal,
    _quote_time,
)
from app.services.trading_calendar import ET


def _refresh_book(sdk, context, row: dict, code: str) -> None:
    """The option trade timestamp can lag. Only use source-timed BBO updates."""
    from app.integrations.moomoo_market_data import MoomooOptionOrderBookProvider

    ready = Event()
    quotes = []

    class Handler(sdk.OrderBookHandlerBase):
        def on_recv_rsp(self, rsp_pb):
            status, payload = super().on_recv_rsp(rsp_pb)
            if status == sdk.RET_OK:
                parsed = MoomooOptionOrderBookProvider._normalize_order_book_payload(payload)
                if parsed and parsed[0] == code:
                    _, bid, ask, _ = parsed
                    stamp = _quote_time(payload.get("svr_recv_time_bid"))
                    now = datetime.now(ET)
                    if (
                        stamp
                        and timedelta(0) <= now - stamp <= MAX_SNAPSHOT_AGE
                        and bid <= ask
                        and all(
                            len(payload[k][0]) > 1 and payload[k][0][1] > 0 for k in ("Bid", "Ask")
                        )
                    ):
                        quotes.append(
                            dict(
                                bid_price=bid,
                                ask_price=ask,
                                update_time=payload["svr_recv_time_bid"],
                                bid_vol=payload["Bid"][0][1],
                                ask_vol=payload["Ask"][0][1],
                            )
                        )
                        ready.set()
            return status, payload

    context.set_handler(Handler())
    status, _ = context.subscribe([code], [sdk.SubType.ORDER_BOOK], subscribe_push=True)
    if status == sdk.RET_OK and ready.wait(2):
        row.update(quotes[-1])


def read_quote(
    host: str, port: int, code: str, end: datetime | None
) -> tuple[Decimal, Decimal | None, Decimal | None]:
    """Return spot, fresh bid and the requested completed regular-session 5m close."""
    import moomoo as sdk

    match = _OPTION.fullmatch(code)
    if not match or match[3] != "C":
        raise ValueError("Expected one US call")
    symbol = match[1]
    underlying = f"US.{symbol}"
    expiry = datetime.strptime(match[2], "%y%m%d").date()
    now = datetime.now(ET)
    if expiry < now.date():
        raise MarketDataError("OPTION_EXPIRED")
    if end is not None:
        if end.tzinfo is None:
            raise ValueError("Expected an aware close time")
        end = end.astimezone(ET)
        if not time(9, 35) <= end.time() <= time(16) or end != now.replace(
            minute=now.minute // 5 * 5, second=0, microsecond=0
        ):
            end = None

    sdk.SysConfig.enable_console_log(False)
    context = sdk.OpenQuoteContext(host=host, port=port)
    close = None
    try:
        if end is not None:
            status, _ = context.subscribe(
                [underlying], [sdk.SubType.K_1M], subscribe_push=False, session=sdk.Session.RTH
            )
            if status == sdk.RET_OK:
                status, frame = context.get_cur_kline(
                    underlying, 16, sdk.KLType.K_1M, sdk.AuType.NONE
                )
                if status == sdk.RET_OK:
                    bars = _completed_bars(underlying, frame, end, last_five=True)
                    if bars:
                        close = Decimal(str(bars[-1].close))
        rows = MoomooMarketDataClient._snapshots(context, (underlying, code), sdk.RET_OK)
        option = rows.get(code, {})
        stamp = _quote_time(option.get("update_time"))
        if stamp and datetime.now(ET) - stamp > MAX_SNAPSHOT_AGE and option.get("option_valid"):
            # An unavailable book must not suppress a valid underlying alert.
            with suppress(Exception):
                _refresh_book(sdk, context, option, code)
    finally:
        with suppress(Exception):
            context.close()

    received = datetime.now(ET)
    stock = rows.get(underlying, {})
    stamp = _quote_time(stock.get("update_time"))
    spot = _decimal(stock.get("last_price"))
    if (
        spot is None
        or stock.get("suspension")
        or stamp is None
        or not timedelta(0) <= received - stamp <= MAX_SNAPSHOT_AGE
    ):
        raise MarketDataError("POSITION_SPOT_UNAVAILABLE")
    if end is not None and received - end >= timedelta(minutes=5):
        close = None
    contract = (symbol, expiry, int(match[4]) / 1000, "CALL")
    book = _valid_book(rows.get(code, {}), received, contract)
    return spot, Decimal(str(book[0])) if book else None, close
