"""FLOW opening context. Same decision boundary for live, replay and shadow books."""

from __future__ import annotations

from datetime import datetime, time

from app.services.flow_opening import classify_entry
from app.services.trading_calendar import ET

ETFS = ("SPY", "QQQ", "GLD")
MODES = {
    "base": "原策略",
    "guard": "排除逆向",
    "trend": "排除逆向与震荡",
    "aligned": "只取同向",
}
# Fixed live selection. A daily shadow result cannot change production.
LIVE_MODE = "base"
LABELS = {"aligned": "同向", "conflict": "逆向", "range": "震荡", "neutral": "待确认"}
START = time(9, 35)
END = time(11, 30)


def allowed(mode: str, relation: str) -> bool:
    if mode not in MODES or relation not in LABELS:
        raise ValueError("Unknown opening policy or relation")
    return (
        mode == "base"
        or (mode == "guard" and relation != "conflict")
        or (mode == "trend" and relation in ("aligned", "neutral"))
        or relation == "aligned"
    )


def entry_context(symbol: str, direction: str, at: datetime, snapshots: dict | None) -> dict | None:
    """Do not apply untested ETF filters to stocks. Equity cards get context only."""
    now = at.astimezone(ET)
    if not snapshots or not time(9, 51) <= now.time() <= END:
        return None
    expected = now.replace(minute=now.minute // 5 * 5, second=0, microsecond=0)
    names = (symbol,) if symbol in ETFS else ("QQQ", "SPY")
    labels = []
    for name in names:
        snap = snapshots.get(name)
        if not snap or snap.get("asof") != expected.isoformat():
            continue
        label = classify_entry(snap, direction)
        if name == symbol:
            return dict(
                asof=snap["asof"],
                mode=LIVE_MODE,
                relation=label,
                regime=snap["regime"],
                mid=snap["mid"],
                headline=(
                    f"{snap['headline']} · {LABELS[label]}"
                    if label in ("aligned", "conflict")
                    else snap["headline"]
                ),
            )
        labels.append(f"{name} {LABELS[label]}")
    if labels:
        return dict(asof=expected.isoformat(), headline=" / ".join(labels) + "（大盘参考）")
    return None


def cut_time(now: datetime) -> datetime:
    return now.replace(minute=now.minute // 5 * 5, second=0, microsecond=0)


def update_board(book: dict, now: datetime, snapshots: dict) -> tuple[str | None, list]:
    """Return the due board version and at most one fresh transition per symbol.

    Called only after entry delivery. A restart never queues stale transitions.
    The original board remains editable even when change notices are rate-limited.
    """
    cut = cut_time(now)
    if not START <= cut.time() <= END or not snapshots:
        return None, []
    stage = cut.strftime("%H:%M")
    version = f"{stage}/" + ",".join(sorted(snapshots))
    if book.get("version") == version:
        return None, []
    opening_slot = stage in ("09:35", "09:45", "10:00")
    changes = []
    update = opening_slot or not book or set(book.get("last", {})) != set(snapshots)
    for symbol, snap in snapshots.items():
        old = book.get("last", {}).get(symbol)
        if not old:
            continue
        switched = (old["regime"], old["side"]) != (snap["regime"], snap["side"])
        # Immediately replace a "next candle" instruction when that candle closes.
        update |= bool(snap.get("first_leg") or old.get("first_leg"))
        update |= switched or snap["mid_state"] != old["mid_state"]
        update |= snap.get("bias", 0) != old.get("bias", 0)
        if stage <= "10:00":
            continue
        update |= snap["headline"] != old["headline"]
        if not switched or snap["regime"] == "pending":
            continue
        elapsed = cut - datetime.fromisoformat(old["asof"])
        if elapsed.total_seconds() != 300 or now.minute != cut.minute:
            continue
        alerts = book.setdefault("alerts", {}).setdefault(symbol, [])
        if len(alerts) < 2 and (
            not alerts or (cut - datetime.fromisoformat(alerts[-1])).total_seconds() >= 900
        ):
            changes.append((symbol, old, snap))
    book["version"] = version
    book["last"] = {
        symbol: {
            k: snap.get(k)
            for k in ("asof", "side", "regime", "mid_state", "headline", "first_leg", "bias")
        }
        for symbol, snap in snapshots.items()
    }
    return version if update else None, changes
