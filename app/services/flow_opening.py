"""Opening structure from closed regular-session minutes only, independent of quotes."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
from functools import lru_cache
from math import isfinite

from app.services.flow_strategy import Bar, _close, _sessions
from app.services.trading_calendar import ET

_MINUTE = timedelta(minutes=1)


def _et(ts: datetime) -> datetime:
    return ts.astimezone(ET) if ts.tzinfo else ts.replace(tzinfo=ET)


@lru_cache(maxsize=512)
def previous_session(day: date) -> date:
    cursor = day - timedelta(days=1)
    while not _close(cursor):
        cursor -= timedelta(days=1)
    return cursor


def _five(rows: list[Bar]) -> Bar:
    return Bar(
        _et(rows[-1].ts),
        rows[0].open,
        max(b.high for b in rows),
        min(b.low for b in rows),
        rows[-1].close,
        sum(b.volume for b in rows),
    )


def _previous(rows: list[Bar], day: date) -> tuple[Bar | None, float | None, float | None]:
    """Partial history can establish the last candle, never a whole-session extreme."""
    if not rows:
        return None, None, None
    prior = previous_session(day)
    end = _close(prior)
    tail = [b for b in rows if end - 5 * _MINUTE < _et(b.ts) <= end]
    if len(tail) != 5 or any(
        _et(b.ts) != end - (4 - i) * _MINUTE
        or not (0 < b.low <= min(b.open, b.close) <= max(b.open, b.close) <= b.high)
        or not all(isfinite(x) for x in (b.open, b.high, b.low, b.close, b.volume))
        or b.volume < 0
        for i, b in enumerate(tail)
    ):
        return None, None, None
    full = _sessions(rows, complete=True).get(prior)
    if not full:
        return _five(tail), None, None
    return _five(tail), max(b.high for b in full), min(b.low for b in full)


def _gap(k: Bar, last: Bar | None) -> tuple[int | None, float | None, float | None]:
    if not last:
        return None, None, None
    if k.low > last.high:
        return 1, last.high, k.low
    if k.high < last.low:
        return -1, k.high, last.low
    return 0, None, None


def _mid_state(rows: list[Bar], gap: int | None, mid: float | None) -> str:
    if mid is None:
        return "前日末根缺失" if gap is None else "无影线缺口"
    if not any(b.low <= mid if gap == 1 else b.high >= mid for b in rows[1:]):
        return "未触及中点"
    price, prior = rows[-1].close, rows[-2].close
    if price == mid:
        return "收在中点"
    if price > mid:
        if prior <= mid:
            return "刚收回中点"
        return "守住中点" if gap == 1 else "站稳中点上方"
    if prior >= mid:
        return "刚跌破中点"
    return "守在中点下方" if gap == -1 else "仍在中点下方"


def _body(k: Bar) -> float:
    return (k.close - k.open) / (k.high - k.low or 1)


def _push(a: Bar, b: Bar) -> int:
    """Two advancing bodies occupying >= 1/3 of each candle, at least one >= 1/2."""
    side = 1 if b.close > b.open else -1
    if side * (b.close - a.close) <= 0:
        return 0
    bodies = [side * _body(k) for k in (a, b)]
    return side if min(bodies) >= 1 / 3 and max(bodies) >= 0.5 else 0


def _structure(
    rows: list[Bar], gap: int | None, mid: float | None
) -> tuple[str, int, str, float | None]:
    """A confirmed leg survives an ordinary pullback, but not a close back through its level."""
    k = rows[0]
    upper_fail = lower_fail = two_tests = False
    regime, side, anchor = "pending", 0, None
    touched = False
    for i, b in enumerate(rows[1:], 1):
        a = rows[i - 1]
        inside = k.low <= b.close <= k.high
        upper = inside and (b.high > k.high or a.close > k.high)
        lower = inside and (b.low < k.low or a.close < k.low)
        # A single outside candle gives no observable order for the two probes.
        two_tests |= (upper and lower_fail) or (lower and upper_fail)
        upper_fail |= upper
        lower_fail |= lower
        if anchor is not None and side * (b.close - anchor) <= 0:
            regime, side, anchor = "pending", 0, None
        if i < 2:
            continue
        # Require a test by the first of the two bodies, not on the follow-through.
        if mid is not None and (a.low <= mid if gap == 1 else a.high >= mid):
            touched = True
        d = _push(a, b)
        edge = k.high if d == 1 else k.low
        if d and d * (a.close - edge) > 0:
            # K1 sets the frame. Only subsequent candles can confirm an outside close.
            if side != d:
                initial = gap or ((k.close > k.open) - (k.close < k.open))
                regime = "reversal" if initial == -d else "continuation"
            side, anchor = d, edge
            upper_fail = lower_fail = two_tests = touched = False
        elif (
            touched
            and d == gap
            and d
            and side != d
            and d * (a.close - mid) > 0
            and d * (b.close - (a.high if d == 1 else a.low)) > 0
        ):
            regime, side, anchor = "reversal", d, mid
            upper_fail = lower_fail = two_tests = touched = False
    if side:
        direction = "上" if side > 0 else "下"
        if anchor == mid:
            return regime, side, f"测试中点后连续向{direction}推进，回调已反转。", anchor
        return regime, side, f"连续两根向{direction}推进后，收盘仍在首根区间外。", anchor
    if two_tests and k.low <= rows[-1].close <= k.high:
        return "range", 0, "上下两侧先后突破失败，收回首根区间。", None
    if rows[-1].close > k.high or rows[-1].close < k.low:
        where = "高点上方" if rows[-1].close > k.high else "低点下方"
        return "pending", 0, f"收在首根{where}，两根跟进尚未确认。", None
    return "pending", 0, "价格还在首根区间内，等待突破。", None


def _levels(price: float, levels: list[float | None], side: int) -> str:
    ahead = sorted(
        {x for x in levels if x is not None and side * (x - price) > 0}, reverse=side < 0
    )
    if not ahead:
        return "观察新高能否站稳" if side > 0 else "观察新低后是否收回"
    values = [f"{x:.4f}".rstrip("0").rstrip(".") for x in ahead[:2]]
    return ("站上 " if side > 0 else "跌破 ") + "，再看 ".join(values)


def opening_snapshot(bars: list[Bar], previous: list[Bar], asof: datetime) -> dict | None:
    """Return the most recent complete five-minute cut, or None for gaps in today's tape."""
    now = _et(asof)
    end = _close(now.date())
    if not end:
        return None
    now = min(now, end)
    cut = now.replace(minute=now.minute // 5 * 5, second=0, microsecond=0)
    if cut < cut.replace(hour=9, minute=35):
        return None
    minutes = _sessions([b for b in bars if _et(b.ts) <= cut], complete=False).get(cut.date())
    if not minutes or minutes[-1].ts != cut:
        return None
    rows = [_five(minutes[i : i + 5]) for i in range(0, len(minutes), 5)]
    k, price = rows[0], rows[-1].close
    last, prev_high, prev_low = _previous(previous, now.date())
    gap, low, high = _gap(k, last)
    mid = float((Decimal(str(low)) + Decimal(str(high))) / 2) if gap else None
    mid_state = _mid_state(rows, gap, mid)
    regime, side, reason, anchor = _structure(rows, gap, mid)
    count = len(rows)
    phase = "首根观察" if count < 3 else "初步判断" if count < 6 else "开盘定性"
    if count > 6:
        phase = "盘中跟踪"
    gap_state = {1: "向上跳空", -1: "向下跳空", 0: "无影线缺口", None: "前日末根缺失"}[gap]
    first = "首根收阳" if k.close > k.open else "首根收阴" if k.close < k.open else "首根平收"
    label = {
        "continuation": "上行延续" if side == 1 else "下行延续",
        "reversal": "向上反转" if side == 1 else "向下反转",
        "range": "区间震荡",
        "pending": "等待确认",
    }[regime]
    # A directional lean is descriptive only. The entry policies use confirmed
    # side/regime, never this preliminary read or the first candle alone.
    bias = side
    if regime == "pending" and count > 1:
        if price > k.high and (mid is None or price > mid):
            bias = 1
        elif price < k.low and (mid is None or price < mid):
            bias = -1
    headline = label
    fit = {
        "continuation": "观察顺势回踩",
        "reversal": "观察反转后的跟进",
        "range": "关注区间边缘，谨慎追突破",
        "pending": "等待结构确认",
    }[regime]
    if count == 1:
        headline = f"{first}，等待确认"
    elif regime == "pending":
        if price < k.low or price > k.high:
            marker = "下破首根低点" if price < k.low else "上破首根高点"
            headline = f"{marker}，等待确认"
        else:
            headline = "首根区间内，等待确认"
    if bias:
        lean = "偏多" if bias > 0 else "偏空"
        if not side:
            check = "反转" if gap == -bias else "延续" if gap else "突破"
            headline = f"{lean} · {check}待确认"
            region = "上方" if bias > 0 else "下方"
            color = "阳" if bias > 0 else "阴"
            boundary = "高点" if bias > 0 else "低点"
            marker = f"首根{boundary}" + ("和缺口中点" if mid is not None else "")
            reason = f"收在{marker}{region}。"
            edge = k.high if bias > 0 else k.low
            pivot = (max if bias > 0 else min)(edge, mid) if mid else edge
            pivot_label = f"{pivot:.4f}".rstrip("0").rstrip(".")
            invalid = "跌回" if bias > 0 else "收回"
            fit = f"等两根有力{color}线连续推进。{invalid} {pivot_label} 则{lean}减弱。"
        else:
            headline = f"{lean} · {label}"
    elif regime == "pending" and mid is not None and mid_state != "未触及中点":
        headline = f"{mid_state}，方向待定"
    # Distinguish early evidence (one qualified close) from a confirmed pair.
    body = _body(rows[-1])
    first_leg = 0
    if count > 1 and not side:
        if price > k.high and body >= 1 / 3:
            first_leg = 1
        elif price < k.low and body <= -1 / 3:
            first_leg = -1
    opening_high = max(r.high for r in rows[:6]) if count >= 6 else None
    opening_low = min(r.low for r in rows[:6]) if count >= 6 else None
    levels = [k.high, k.low, low, mid, high, opening_high, opening_low, prev_high, prev_low]
    return {
        "asof": cut.isoformat(),
        "phase": phase,
        "regime": regime,
        "side": side,
        "headline": headline,
        "bias": bias,
        "anchor": anchor,
        "first_leg": first_leg,
        "needs_half": bool(first_leg and abs(body) < 0.5),
        "initial": gap or ((k.close > k.open) - (k.close < k.open)),
        "reason": f"{gap_state}，{first}。{reason}",
        "up": _levels(price, levels, 1),
        "down": _levels(price, levels, -1),
        "fit": fit,
        "gap": gap,
        "gap_state": gap_state,
        "mid": mid,
        "mid_state": mid_state,
        "prev_high": prev_high,
        "prev_low": prev_low,
        "prev_last_high": last.high if last else None,
        "prev_last_low": last.low if last else None,
        "k1_high": k.high,
        "k1_low": k.low,
        "opening_high": opening_high,
        "opening_low": opening_low,
        "gap_high": high,
        "gap_low": low,
        "open": k.open,
        "price": price,
        "bars": [
            {
                "time": r.ts.strftime("%H:%M"),
                "open": r.open,
                "high": r.high,
                "low": r.low,
                "close": r.close,
            }
            for r in rows
        ],
    }


def classify_entry(snapshot: dict | None, side: str) -> str:
    """Measure a candidate against structure known at entry. Unknown evidence stays neutral."""
    if not snapshot or side not in ("CALL", "PUT"):
        return "neutral"
    if snapshot.get("regime") == "range":
        return "range"
    bias = snapshot.get("side")
    if snapshot.get("regime") not in ("continuation", "reversal") or bias not in (-1, 1):
        return "neutral"
    return "aligned" if bias == (1 if side == "CALL" else -1) else "conflict"
