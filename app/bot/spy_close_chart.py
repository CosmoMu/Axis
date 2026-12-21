"""Compact SPY close estimate and signed dollar GEX on one Discord image."""

from __future__ import annotations

import math
from functools import partial
from io import BytesIO
from typing import TYPE_CHECKING

from PIL import Image, ImageDraw

from app.bot.flow_chart import _font
from app.market_intelligence.gex_explorer.models import GexByStrike, GexSnapshot
from app.services.trading_calendar import ET

if TYPE_CHECKING:
    from app.services.spy_direction import Direction

_BG, _PANEL, _GRID = "#090E14", "#10171F", "#26323D"
_WHITE, _MUTED, _GOLD = "#F3F6F8", "#AABAC8", "#F8CC75"
_GREEN, _RED, _NEUTRAL = "#5CD7AE", "#FF7487", "#A4BFDE"
_DIRECTION_HEIGHT = 136
_WIDTH, _HEIGHT = 1200, 760
_LEFT, _RIGHT, _ZERO, _HALF = 148, 1132, 492, 150


def _millions(usd: float) -> str:
    """Engine values are dollars per 1% move. Never round a small nonzero to zero."""
    if not usd:
        return "0"
    n = usd / 1_000_000
    if abs(n) < 0.01 or abs(n) >= 100_000:
        return f"{n:+.2g}"
    decimals = max(0, 2 - math.floor(math.log10(abs(n))))
    text = f"{n:+,.{decimals}f}"
    return text.rstrip("0").rstrip(".") if decimals else text


def _window(snapshot: GexSnapshot) -> list[GexByStrike]:
    """Keep real, unbucketed strikes only. A missing strike is a gap, not a zero."""
    today = snapshot.timestamp_et.astimezone(ET).date()
    if (
        snapshot.ticker != "SPY"
        or len(snapshot.expirations) != 1
        or snapshot.expirations[0].expiration != today
    ):
        raise ValueError("Expected a SPY 0DTE snapshot")
    points = sorted(snapshot.by_strike, key=lambda point: point.strike)
    if (
        not points
        or any(not math.isfinite(p.net_gex) or not 0 < p.strike < math.inf for p in points)
        or len({p.strike for p in points}) != len(points)
    ):
        raise ValueError("Invalid GEX strike series")
    focus = min(range(len(points)), key=lambda i: abs(points[i].strike - snapshot.spot))
    start = max(0, min(focus - 7, len(points) - 15))
    return points[start : start + 15]


def _label(draw, x, y, text, size, color=_WHITE, anchor="lm", *, english=None):
    font, cjk = _font(size, latin=english is None)
    draw.text(
        (x, y),
        text if cjk or english is None else english,
        fill=color,
        font=font,
        anchor=anchor,
    )


def _png(image: Image.Image) -> bytes:
    output = BytesIO()
    image.save(output, "PNG")
    return output.getvalue()


def _direction(draw: ImageDraw.ImageDraw, direction: Direction):
    label = partial(_label, draw)
    # Geometric arrows keep the three states readable without emoji fonts.
    color, name, angle = {
        "偏多": (_GREEN, "Up", -math.pi / 4),
        "偏空": (_RED, "Down", math.pi / 4),
        "中性": (_NEUTRAL, "Neutral", 0),
    }[direction.bias]
    start = direction.asof.astimezone(ET)
    end = direction.until.astimezone(ET)
    draw.rounded_rectangle((20, 257, 1180, 373), 18, _PANEL)
    draw.ellipse((49, 274, 131, 356), fill=_BG, outline=_GRID, width=2)
    arrow = [(-25, -4), (6, -4), (6, -17), (26, 0), (6, 17), (6, 4), (-25, 4)]
    c, s = math.cos(angle), math.sin(angle)
    draw.polygon(
        [(90 + round(x * c - y * s), 315 + round(x * s + y * c)) for x, y in arrow],
        fill=color,
    )
    label(154, 313, direction.bias, 53, color, english=name)
    draw.line((352, 277, 352, 353), _GRID, 2)
    label(399, 286, "未来 5 分钟 · 实验", 30, _MUTED, english="Next 5 min · Beta")
    label(396, 340, f"{start:%H:%M}–{end:%H:%M} ET", 38)
    draw.line((775, 277, 775, 353), _GRID, 2)
    label(821, 286, "近 5 分钟区间", 30, _MUTED, english="Last 5 min range")
    label(818, 340, f"{direction.low:.2f} – {direction.high:.2f}", 38)


def render_direction(direction: Direction, spot: float) -> bytes:
    """Only when SPY is fresh but the options failed their own coverage checks."""
    image = Image.new("RGB", (_WIDTH, 393), _BG)
    draw = ImageDraw.Draw(image)
    label = partial(_label, draw)
    label(36, 47, "AXIS", 36, _GREEN)
    draw.line((153, 28, 153, 66), _GRID, 3)
    label(181, 47, "SPY", 35)
    label(1164, 47, f"{direction.asof:%m/%d    %H:%M} ET", 31, _MUTED, "rm")
    draw.line((36, 90, 1164, 90), _GRID, 2)
    label(40, 132, "参考价", 30, _MUTED, english="Spot")
    label(38, 197, f"${spot:.2f}", 62)
    draw.line((352, 122, 352, 222), _GRID, 2)
    label(399, 132, "期权数据不足", 30, _GOLD, english="Limited options data")
    label(396, 198, "本轮暂停 GEX 和收盘估计", 40, english="GEX and close estimate paused")
    _direction(draw, direction)
    return _png(image)


def render(
    snapshot: GexSnapshot,
    center: float,
    lower: float,
    upper: float,
    direction: Direction | None = None,
) -> bytes:
    """Show the estimate above the plot and spot below, even when they coincide."""
    if not (0 < snapshot.spot < math.inf and 0 < lower <= center <= upper < math.inf):
        raise ValueError("Invalid SPY close estimate")
    points = _window(snapshot)
    gap = _DIRECTION_HEIGHT if direction is not None else 0
    image = Image.new("RGB", (_WIDTH, _HEIGHT + gap), _BG)
    draw = ImageDraw.Draw(image)

    label = partial(_label, draw)

    label(36, 47, "AXIS", 36, _GREEN)
    draw.line((153, 28, 153, 66), _GRID, 3)
    label(181, 47, "SPY   /   0DTE", 35)
    stamp = snapshot.timestamp_et.astimezone(ET)
    label(1164, 47, f"{stamp:%m/%d    %H:%M} ET", 31, _MUTED, "rm")
    draw.line((36, 90, 1164, 90), _GRID, 2)

    draw.ellipse((42, 124, 62, 144), fill=_GOLD)
    label(79, 132, "预估收盘", 30, _GOLD, english="Close estimate")
    label(38, 197, f"${center:.2f}", 62, _GOLD)
    draw.line((352, 122, 352, 222), _GRID, 2)
    label(399, 132, "收盘参考区间", 30, _MUTED, english="Estimated range")
    label(396, 198, f"{lower:.2f} – {upper:.2f}", 48)
    draw.line((878, 122, 878, 222), _GRID, 2)
    draw.polygon([(927, 143), (938, 124), (949, 143)], fill=_WHITE)
    label(961, 132, "参考价", 30, _MUTED, english="Spot")
    label(925, 197, f"${snapshot.spot:.2f}", 53)

    if direction is not None:
        _direction(draw, direction)

    zero = _ZERO + gap
    draw.rounded_rectangle((20, 257 + gap, 1180, 742 + gap), 18, _PANEL)
    label(47, 298 + gap, "行权价 · 净 GEX", 30, english="Strike · Net GEX")
    label(1152, 298 + gap, "标的变动 1% · 百万美元", 27, _MUTED, "rm", english="$M per 1% move")

    strikes = [p.strike for p in points]
    step = min((b - a for a, b in zip(strikes, strikes[1:], strict=False)), default=1.0)
    left = min(strikes[0], snapshot.spot, center) - step / 2
    right = max(strikes[-1], snapshot.spot, center) + step / 2
    scale = (_RIGHT - _LEFT) / (right - left)

    def x(price: float) -> int:
        return round(_LEFT + (min(right, max(left, price)) - left) * scale)

    top, bottom = zero - _HALF, zero + _HALF
    # Equal headroom for the peak labels and the upper range marker.
    limit = max(abs(p.net_gex) for p in points) * 1.4

    def bar_height(exposure: float) -> int:
        return max(1, round(abs(exposure) / limit * _HALF)) if exposure else 0

    draw.rectangle((x(lower), top, x(upper), bottom), fill="#25262A")
    for tick in (-1, -0.5, 0, 0.5, 1):
        if tick and not limit:
            continue
        y = round(zero - _HALF * tick)
        draw.line((_LEFT, y, _RIGHT, y), _GRID if tick else "#82909C", 2)
        label(_LEFT - 15, y, _millions(limit * tick), 24, _MUTED, "rm")

    # Shared linear scale on both sides. Highlight one extreme of each sign.
    width = min(23, max(1, round(step * scale * 0.31)))
    last_right = _LEFT - 30
    for p in points:
        px = x(p.strike)
        if p.net_gex:
            sign = 1 if p.net_gex > 0 else -1
            height = bar_height(p.net_gex)
            py = zero - sign * height
            color = _GREEN if sign > 0 else _RED
            draw.rounded_rectangle(
                (px - width, min(zero, py), px + width, max(zero, py)),
                radius=min(6, height // 2),
                fill=color,
            )
        text = f"{p.strike:g}"
        half = draw.textlength(text, font=_font(27, latin=True)[0]) / 2
        if px - half > last_right + 5:
            label(px, 700 + gap, text, 27, _MUTED, "mm")
            last_right = px + half

    for sign, color in ((1, _GREEN), (-1, _RED)):
        p = max(points, key=lambda point: sign * point.net_gex)
        if sign * p.net_gex <= 0:
            continue
        px = min(_RIGHT - 55, max(_LEFT + 55, x(p.strike)))
        py = zero - sign * (bar_height(p.net_gex) + 21)
        label(px, py, _millions(p.net_gex), 26, color, "mm")

    draw.line((x(lower), top, x(upper), top), _GOLD, 4)
    cx, sx = x(center), x(snapshot.spot)
    draw.ellipse((cx - 10, top - 10, cx + 10, top + 10), _GOLD, _PANEL, 2)
    draw.polygon([(sx - 11, bottom + 23), (sx, bottom + 4), (sx + 11, bottom + 23)], _WHITE)
    return _png(image)
