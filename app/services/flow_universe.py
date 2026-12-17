"""Active FLOW subscriptions and the corresponding historical coverage requirements."""

from datetime import date

ACTIVE_ETFS = ("SPY", "QQQ")
ACTIVE_SYMBOLS = (*ACTIVE_ETFS, "NVDA", "AMD", "TSLA", "AAPL", "MSFT")
GOLD_RETIRED = date(2026, 12, 17)


def coverage_symbols(day: date, *, opening: bool = False) -> tuple[str, ...]:
    symbols = ACTIVE_ETFS if opening else ACTIVE_SYMBOLS
    return symbols if day >= GOLD_RETIRED else (*symbols, "GLD")
