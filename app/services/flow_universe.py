"""Per-session FLOW subscriptions. Replay does not consult today's ranking."""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date

ACTIVE_ETFS = ("SPY", "QQQ")
BASE_SYMBOLS = (*ACTIVE_ETFS, "NVDA", "AMD", "TSLA", "AAPL", "MSFT")
ACTIVE_SYMBOLS = (*BASE_SYMBOLS, "MU", "META", "GOOGL", "SNDK", "SPCX")
GOLD_RETIRED = date(2026, 12, 17)
EXPANDED_FULL_DAY = date(2026, 12, 18)
HOT_LIMIT = 15
HOT_SOURCE = "moomoo.US.AVERAGE_HEAT"
# GOOGL is already covered. Futures/index reference roots are not equity candidates.
_EXCLUDE = {"GOOG", "SPX", "SPXW", "MNQ", "NQ", "MES", "ES", "MGC", "GC", "GLD"}
_symbols = ContextVar("flow_symbols", default=ACTIVE_SYMBOLS)


def coverage_symbols(day: date, *, opening: bool = False) -> tuple[str, ...]:
    if opening:
        return ACTIVE_ETFS if day >= GOLD_RETIRED else (*ACTIVE_ETFS, "GLD")
    if day < GOLD_RETIRED:
        return (*BASE_SYMBOLS, "GLD")
    return BASE_SYMBOLS if day < EXPANDED_FULL_DAY else ACTIVE_SYMBOLS


def valid_root(symbol: str) -> bool:
    return bool(re.fullmatch(r"[A-Z]{1,5}", symbol)) and symbol not in _EXCLUDE


def extra_symbols(values: Iterable[str]) -> tuple[str, ...]:
    return tuple(
        dict.fromkeys(
            s for s in values if isinstance(s, str) and s not in ACTIVE_SYMBOLS and valid_root(s)
        )
    )[:HOT_LIMIT]


def ranked_stocks(heat: list[dict], securities: list[dict]) -> tuple[str, ...]:
    """Join by the full US code. Filter before taking the first 15 eligible names."""
    listed = {
        row["code"]
        for row in securities
        if row.get("stock_type") == "STOCK"
        and row.get("delisting") is False
        and row.get("suspension") in (False, "N/A")
        and isinstance(row.get("code"), str)
    }
    ranked = []
    for row in heat:
        code = row.get("security")
        average = row.get("average_heat")
        if (
            isinstance(code, str)
            and code.startswith("US.")
            and code in listed
            and isinstance(average, (float, int))
            and not isinstance(average, bool)
            and math.isfinite(average)
            and average > 0
        ):
            ranked.append((code[3:], average))
    ranked.sort(key=lambda pair: -pair[1])
    return extra_symbols(symbol for symbol, _ in ranked)


def live_symbols() -> tuple[str, ...]:
    return _symbols.get()


def live_equities() -> tuple[str, ...]:
    return tuple(s for s in live_symbols() if s not in ACTIVE_ETFS)


@contextmanager
def session_symbols(extras: Iterable[str]) -> Iterator[None]:
    """Task-local so SDK workers inherit the same snapshot via asyncio.to_thread."""
    token = _symbols.set((*ACTIVE_SYMBOLS, *extra_symbols(extras)))
    try:
        yield
    finally:
        _symbols.reset(token)
