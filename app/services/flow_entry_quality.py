"""Read-only entry diagnostics. Nothing here can generate an order or a channel alert."""

from __future__ import annotations

from datetime import datetime, timedelta
from math import isfinite

from app.services.flow_strategy import Bar
from app.services.flow_weighted import _atr

MAX_STRETCH = 2.0
FILTERS = {
    "distance": "限制追价",
    "retain": "限制追价并守住一半突破幅度",
    "pullback": "确认价回到预警价附近",
}


def quality(item: dict, rows: list[Bar]) -> dict | None:
    """Use only the closed prefix ending at due. Freeze volatility BEFORE the warning."""
    if not rows or item.get("side") not in {"CALL", "PUT"}:
        return None
    start = datetime.fromisoformat(item["ts"])
    due = datetime.fromisoformat(item["due"])
    if rows[-1].ts != due or start.date() != due.date() or not start.tzinfo or not due.tzinfo:
        return None
    delay, remainder = divmod(due - start, timedelta(minutes=1))
    index = len(rows) - 1 - delay
    if not 1 <= delay <= 3 or remainder or index < 15:
        return None
    if any(rows[-1 - i].ts != due - timedelta(minutes=i) for i in range(1, delay + 16)):
        return None
    atr = _atr(rows, index)
    side = 1 if item["side"] == "CALL" else -1
    warning = side * (rows[index].close - item["level"])
    distance = side * (rows[-1].close - item["level"])
    if rows[index].close != item["price"] or not all(
        isfinite(v) and v > 0 for v in (atr, warning, distance)
    ):
        return None
    within = distance <= MAX_STRETCH * atr
    return {
        "atr": atr,
        "delay": delay,
        "stretch": distance / atr,
        "retained": distance / warning,
        "distance": within,
        "retain": within and distance >= 0.5 * warning,
        "pullback": within and distance <= warning,
    }
