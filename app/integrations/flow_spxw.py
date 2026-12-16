"""Read-only, same-expiry SPXW comparisons. Never supply a substitute SPY quote."""

from __future__ import annotations

import math
import re
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.integrations.flow_quotes import OptionQuote

# A search window is not a conversion formula. Only actual PM series with fresh
# two-sided books and a close signed Delta can appear in a response.
MAX_CANDIDATES = 41
MAX_SKEW = timedelta(seconds=5)
MAX_DELTA_DIFFERENCE = 0.06


def weekly_listings(rows: list[dict], expiry: date) -> dict[str, tuple[str, date, float, str]]:
    pattern = re.compile(rf"US\.SPXW{expiry:%y%m%d}([CP])([1-9][0-9]{{0,7}})")
    result = {}
    for row in rows:
        code = row.get("code")
        match = pattern.fullmatch(code) if isinstance(code, str) else None
        if not match:
            continue
        side = "CALL" if match[1] == "C" else "PUT"
        strike = int(match[2]) / 1000
        if (
            row.get("stock_owner") == "US..SPX"
            and row.get("option_type") == side
            and row.get("option_settlement_mode") == "PM"
            and row.get("option_standard_type") == "STANDARD"
            and row.get("strike_price") == strike
            and str(row.get("strike_time"))[:10] == expiry.isoformat()
            and row.get("lot_size") == 100
            and not row.get("suspension")
        ):
            result[code] = (".SPX", expiry, strike, side)
    return result


def comparison_codes(listings: dict, side: str, strike: float) -> list[str]:
    # Only limit the snapshot size here. The final rank never uses a fixed multiplier.
    keys = (code for code, info in listings.items() if info[3] == side)
    return sorted(keys, key=lambda code: abs(listings[code][2] - 10 * strike))[:MAX_CANDIDATES]


def match_delta(
    spy_code: str, books: dict[str, OptionQuote], now: datetime, max_age: timedelta
) -> dict | None:
    def valid(q):
        return (
            q.delta is not None
            and 0.05 <= (q.delta if q.side == "CALL" else -q.delta) <= 0.95
            and timedelta(0) <= now - q.timestamp <= max_age
            and 0 < q.bid <= q.ask < math.inf
            and 2 * (q.ask - q.bid) <= 0.12 * (q.ask + q.bid)
        )

    source = books.get(spy_code)
    if not source or source.symbol != "SPY" or not valid(source):
        return None
    ranked = []
    for code, q in books.items():
        if not (
            code.startswith("US.SPXW")
            and q.symbol == ".SPX"
            and q.expiry == source.expiry
            and q.side == source.side
            and valid(q)
            and abs(q.timestamp - source.timestamp) <= MAX_SKEW
        ):
            continue
        gap = abs(q.delta - source.delta)
        if gap <= MAX_DELTA_DIFFERENCE + 1e-12:
            ranked.append((gap, (q.ask - q.bid) / (q.ask + q.bid), -q.timestamp.timestamp(), code))
    if not ranked:
        return None
    best = books[min(ranked)[-1]]
    return {
        "code": best.code,
        "contract": f"SPXW {best.expiry:%m/%d} {best.strike:g}{best.side[0]}",
        "spy_delta": source.delta,
        "delta": best.delta,
        "bid": best.bid,
        "ask": best.ask,
        "quote_at": best.timestamp.isoformat(),
        "spy_quote_at": source.timestamp.isoformat(),
    }
