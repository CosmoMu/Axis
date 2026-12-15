"""Render an underlying-price snapshot at a completed FLOW signal minute."""

from __future__ import annotations

import io
import math
from collections.abc import Sequence
from datetime import datetime, timedelta
from functools import lru_cache

from PIL import Image, ImageDraw, ImageFont

from app.services.flow_strategy import LABELS, Bar, Signal
from app.services.flow_weighted import FAMILIES
from app.services.trading_calendar import ET

_CJK_FONTS = (
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/System/Library/Fonts/PingFang.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "msyh.ttc",
)
_WHITE, _GREY, _GRID = "#f4f6f8", "#a0afbe", "#222d38"
_GREEN, _RED, _GOLD = "#66dfb6", "#ff7786", "#f4c16d"


@lru_cache(maxsize=12)
def _font(size: int, *, latin: bool = False) -> tuple[ImageFont.FreeTypeFont, bool]:
    choices = ("Arial Bold.ttf", "DejaVuSans-Bold.ttf") if latin else _CJK_FONTS
    for path in choices:
        try:
            return ImageFont.truetype(path, size), not latin
        except OSError:
            continue
    return ImageFont.load_default(size=size), False


def _local(ts: datetime) -> datetime:
    return ts.astimezone(ET) if ts.tzinfo else ts.replace(tzinfo=ET)


def _context(bars: Sequence[Bar], signal: Signal) -> tuple[list[Bar], list[float | None]]:
    until = _local(signal.ts)
    start = until.replace(hour=9, minute=30, second=0, microsecond=0)
    session = [b for b in bars if start < _local(b.ts) <= until]
    if not session or _local(session[-1].ts) != until:
        raise ValueError("Missing FLOW signal bar")
    previous = _local(session[0].ts) - timedelta(minutes=1)
    complete = previous == start
    volume = turnover = 0.0
    vwap: list[float | None] = []
    for b in session:
        if (
            _local(b.ts) - previous != timedelta(minutes=1)
            or not all(math.isfinite(x) for x in (b.open, b.high, b.low, b.close, b.volume))
            or not 0 < b.low <= min(b.open, b.close) <= max(b.open, b.close) <= b.high
            or b.volume < 0
        ):
            raise ValueError("Invalid FLOW minute history")
        previous = _local(b.ts)
        turnover += (b.high + b.low + b.close) / 3 * b.volume
        volume += b.volume
        vwap.append(turnover / volume if complete and volume else None)
    # The moving display window must not reset the full session's VWAP.
    return session[-48:], vwap[-48:]


def render_flow_chart(symbol: str, bars: Sequence[Bar], signal: Signal) -> bytes:
    """Render the last 48 completed bars, excluding later bars on historical replay."""
    rows, vwaps = _context(bars, signal)
    until = _local(signal.ts)
    is_call = signal.direction == "CALL"
    accent = _GREEN if is_call else _RED
    prices = [signal.reference, signal.stop, signal.target]
    if signal.direction not in {"CALL", "PUT"} or not all(
        math.isfinite(p) and p > 0 for p in prices
    ):
        raise ValueError("Invalid FLOW price levels")
    prices += [b.low for b in rows] + [b.high for b in rows]
    prices += [p for p in vwaps if p is not None]
    span = max(max(prices) - min(prices), 0.05)
    bottom, top = min(prices) - span * 0.11, max(prices) + span * 0.11
    image = Image.new("RGB", (1280, 850), "#090e14")
    draw = ImageDraw.Draw(image)

    def label(x, y, cn, en, size, color=_WHITE, anchor="lm", *, latin=False):
        font, cjk = _font(size, latin=latin)
        draw.text((x, y), cn if cjk else en, font=font, anchor=anchor, fill=color)

    def number(x, y, value, size, color=_WHITE, anchor="lm"):
        label(x, y, value, value, size, color, anchor, latin=True)

    number(32, 51, "AXIS", 38, _GREEN)
    draw.line((154, 29, 154, 73), _GRID, 3)
    number(178, 51, symbol.removeprefix("US."), 44)
    label(375, 51, "1 分钟", "1 MIN", 28, _GREY)
    number(1244, 51, until.strftime("%Y-%m-%d    %H:%M ET"), 30, _GREY, "rm")
    draw.rounded_rectangle((32, 98, 155, 149), 12, "#13372f" if is_call else "#3e2029")
    label(94, 122, "看涨" if is_call else "看跌", signal.direction, 28, accent, "mm")
    label(179, 123, (FAMILIES | LABELS)[signal.strategy], signal.strategy.upper(), 30)
    if vwaps[-1] is not None:
        number(1244, 123, f"VWAP   {vwaps[-1]:.2f}", 29, _GOLD, "rm")

    left, right, y1, y2 = 122, 1018, 185, 626
    pitch = (right - left - 28) / max(len(rows), 12)
    half = round(min(12, pitch * 0.31))
    xx = [round(right - 22 - pitch * (len(rows) - 1 - i)) for i in range(len(rows))]

    def y_of(p: float) -> int:
        return round(y2 - (p - bottom) / (top - bottom) * (y2 - y1))

    for i in range(6):
        value = bottom + (top - bottom) * i / 5
        y = y_of(value)
        draw.line((left, y, right, y), _GRID, 2)
        number(left - 13, y, f"{value:.2f}", 24, _GREY, "rm")
    ticks = min(5, 1 + int((xx[-1] - xx[0]) / 160))
    for i in range(ticks):
        pos = round((len(rows) - 1) * i / max(1, ticks - 1))
        x = xx[pos]
        draw.line((x, y1, x, 744), _GRID)
        number(x, 774, _local(rows[pos].ts).strftime("%H:%M"), 24, _GREY, "mm")

    levels = sorted(
        [
            (y_of(signal.target), "目标", "TP", _GREEN, signal.target),
            (y_of(signal.reference), "触发", "REF", _WHITE, signal.reference),
            (y_of(signal.stop), "止损", "SL", _RED, signal.stop),
        ]
    )
    last_y = y1 - 70
    for i, (y, cn, en, color, price) in enumerate(levels):
        # Retain the actual y coordinate even when adjacent price tags need spacing.
        tag = min(y2 - (2 - i) * 64, max(last_y + 64, y))
        last_y = tag
        for x in range(left, right - 8, 20):
            draw.line((x, y, x + 9, y), color, 2)
        draw.line((right - 8, y, 1036, tag), color, 2)
        draw.rounded_rectangle((1036, tag - 26, 1250, tag + 26), 9, "#121c25", color, 2)
        label(1048, tag, cn, en, 25, color)
        number(1238, tag, f"{price:.2f}", 29, color, "rm")

    peak = max(b.volume for b in rows) or 1
    line = []
    for x, bar, vwap in zip(xx, rows, vwaps, strict=True):
        up = bar.close >= bar.open
        color = _WHITE if up else _RED
        draw.line((x, y_of(bar.high), x, y_of(bar.low)), color, 2)
        a, b = sorted([y_of(bar.open), y_of(bar.close)])
        draw.rectangle((x - half, a, x + half, max(b, a + 2)), color)
        if bar.volume:
            draw.rectangle(
                (x - half, 744 - round(84 * bar.volume / peak), x + half, 744),
                "#657984" if up else "#854555",
            )
        if vwap is not None:
            line.append((x, y_of(vwap)))
    if len(line) > 1:
        draw.line(line, _GOLD, 4, joint="curve")
    x, y = xx[-1], y_of(signal.reference)
    draw.ellipse((x - 11, y - 11, x + 11, y + 11), accent, "#090e14", 4)
    label(1040, 717, "成交量", "VOLUME", 24, _GREY)
    draw.line((32, 801, 1248, 801), _GRID, 2)
    label(32, 825, "标的价格 · 信号观察", "UNDERLYING / SIGNAL", 23, _GREY)
    number(1244, 825, "AXIS FLOW", 22, _GREY, "rm")
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()
