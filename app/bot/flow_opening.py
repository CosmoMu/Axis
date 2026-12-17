"""Discord opening brief and price chart, from the same completed 5-minute snapshots."""

from __future__ import annotations

from datetime import datetime
from io import BytesIO

import discord
from PIL import Image, ImageDraw

from app.bot.flow_chart import _font
from app.services.flow_universe import ACTIVE_ETFS
from app.services.trading_calendar import ET

_MISSING = "缺少当日完整行情"
_BG, _GRID, _WHITE, _GREY = "#081211", "#233431", "#f3faf8", "#abc0bb"
_MINT, _UP, _DOWN, _GOLD = "#86e6c8", "#56e6ac", "#ff8585", "#ffd180"


def _asof(snapshot: dict) -> datetime:
    at = datetime.fromisoformat(snapshot["asof"])
    return at.astimezone(ET) if at.tzinfo else at.replace(tzinfo=ET)


def _current(snapshots: dict[str, dict]) -> tuple[datetime | None, dict[str, dict]]:
    # Do not present an older quote as current under the shared timestamp.
    data = {s: snapshots[s] for s in ACTIVE_ETFS if snapshots.get(s)}
    latest = max(map(_asof, data.values()), default=None)
    return latest, {s: snap for s, snap in data.items() if _asof(snap) == latest}


def _scenario(snap: dict, direction: int) -> str:
    up = direction == 1
    edge = _quote(snap["k1_high" if up else "k1_low"])
    color, zone, move, sign = ("阳", "上", "高", "↑") if up else ("阴", "下", "低", "↓")
    name = "看涨" if up else "看跌"
    base = snap["initial"]
    label = "延续" if base == direction else "反转" if base else "突破"
    if snap["side"] == direction:
        anchor = _quote(snap["anchor"])
        label = "中点反转" if snap["anchor"] == snap["mid"] else label
        invalid = "不高于" if up else "不低于"
        condition = f"已确认。收盘{invalid} {anchor} 则失效。"
    elif snap["first_leg"] == direction:
        threshold = "至少 1/2" if snap["needs_half"] else "至少 1/3"
        condition = (
            f"已有 1 根{color}线。下一根收{color}且收盘{move}于 {_quote(snap['price'])}"
            f"（实体{threshold}）。"
        )
    else:
        condition = f"连续两根{color}线收在 {edge} {zone}方，第二根收得更{move}。"
    return f"**{sign} {name}{label}**　{condition}"


def _directions(snap: dict) -> str:
    mid = snap["mid"]
    reference = f"首根 {_quote(snap['k1_low'])}–{_quote(snap['k1_high'])}"
    if mid is not None:
        reference += f" · 缺口中点 {_quote(mid)}"
    lead = snap["bias"] or snap["first_leg"] or 1
    notes = [snap["reason"], reference, _scenario(snap, lead), _scenario(snap, -lead)]
    if snap["bias"] and not snap["side"]:
        up = snap["bias"] > 0
        pivot = snap["k1_high" if up else "k1_low"]
        if mid is not None:
            pivot = (max if up else min)(mid, pivot)
        action = "不高于" if up else "不低于"
        bias = "偏多" if up else "偏空"
        notes.append(f"**{bias}失效**　收盘{action} {_quote(pivot)}。届时重新判断。")
    elif mid is not None and snap["mid_state"] != "未触及中点" and snap["anchor"] != mid:
        notes.append(f"**中点观察**　{snap['mid_state']}。")
    return "\n".join(notes)


_RULES = (
    "只看 5 分钟收盘。首根划定区间，不计入确认。两根实体各占全长至少 1/3，"
    "其中一根至少 1/2。\n"
    "**震荡**　先后试破两侧都收回区间。单边失败只说明受阻。\n"
    "**中点反转**　高开回踩后，一根阳线收在中点上方，下一根阳线收过它的最高价。"
    "低开反弹后，一根阴线收在中点下方，下一根阴线收破它的最低价。"
)


def _details(snap: dict) -> str:
    if "first_leg" in snap:
        return _directions(snap)
    reference = []
    if "open" in snap:
        reference.append(f"开盘 {snap['open']:.2f}")
    if snap.get("mid") is not None:
        reference.append(f"缺口中点 {snap['mid']:.4f}".rstrip("0").rstrip("."))
    lines = [
        snap.get("reason"),
        " · ".join(reference),
        f"↑  {snap['up']}" if snap.get("up") else "",
        f"↓  {snap['down']}" if snap.get("down") else "",
        f"**策略**　{snap['fit']}" if snap.get("fit") else "",
    ]
    return "\n".join(filter(None, lines)) or "等待确认"


def _quote(value: float) -> str:
    # A gap midpoint can sit half a cent away from a whole-cent quote.
    rounded = round(value, 4)
    return f"{rounded:.2f}" if rounded == round(rounded, 2) else f"{rounded:.4f}".rstrip("0")


def _price(snap: dict) -> str:
    return f"　${_quote(snap['price'])}" if snap.get("price") is not None else ""


def opening_card(snapshots: dict[str, dict], *, replay: bool = False) -> discord.Embed:
    """One editable session brief, with one field per instrument."""
    at, data = _current(snapshots)
    phase = next(iter(data.values()), {}).get("phase", "等待行情")
    stamp = f"`{at:%Y-%m-%d %H:%M} ET`" if at else ""
    card = discord.Embed(
        title="AXIS · 早盘结构分析",
        description=("**历史回放** · " if replay else "") + f"{phase}　{stamp}",
        color=0x86E6C8,
    )
    for symbol in ACTIVE_ETFS:
        snap = data.get(symbol)
        if not snap:
            card.add_field(name=symbol, value=_MISSING, inline=False)
            continue
        card.add_field(
            name=f"{symbol} · {snap['headline']}{_price(snap)}",
            value=_details(snap),
            inline=False,
        )
    if any("first_leg" in item for item in data.values()):
        card.add_field(name="AXIS 如何确认", value=_RULES, inline=False)
    card.set_image(url="attachment://opening.png")
    card.set_footer(text="仅用已收盘的 5 分钟线 · 观察条件不代表入场信号")
    return card


def opening_change(symbol: str, snapshot: dict, previous: dict) -> discord.Embed:
    """A compact, standalone alert linking the previous reading to the new one."""
    side = snapshot["side"]
    color = {1: 0x56E6AC, -1: 0xFF8585}.get(side, 0xFFD180)
    title = f"AXIS · {symbol} 开盘结构变化{_price(snapshot)}"
    summary = f"{previous['headline']} → **{snapshot['headline']}**"
    if snapshot["regime"] == "range":
        title = f"🟡 {symbol} · 震荡已确认{_price(snapshot)}"
        low, high = _quote(snapshot["k1_low"]), _quote(snapshot["k1_high"])
        detail = f"两侧先后突破失败，收回首根区间 **{low}–{high}**。"
    elif side and snapshot.get("anchor") is not None:
        arrow, body, zone, edge, invalid = (
            ("🟢", "阳", "上", "高", "不高于") if side == 1 else ("🔴", "阴", "下", "低", "不低于")
        )
        level = _quote(snapshot["anchor"])
        direction = "向上" if side == 1 else "向下"
        if snapshot["anchor"] == snapshot.get("mid"):
            name = f"中点{direction}反转"
            reason = (
                f"测试缺口中点 {level} 后，连续两根{body}线，第二根收在前一根最{edge}价{zone}方。"
            )
        else:
            name = direction + ("反转" if snapshot["regime"] == "reversal" else "延续")
            reason = f"连续两根{body}线收在首根{edge}点 {level} {zone}方，第二根收得更{edge}。"
        title = f"{arrow} {symbol} · {name}已确认{_price(snapshot)}"
        summary = f"上次判断　{previous['headline']}"
        a, b = snapshot["bars"][-2:]
        detail = (
            f"**确认依据**　{reason}\n"
            f"{a['time']}　{_quote(a['close'])}　→　{b['time']}　{_quote(b['close'])}\n"
            f"**失效条件**　5 分钟收盘{invalid} {level}。"
        )
    else:
        detail = _details(snapshot)
    card = discord.Embed(
        title=title,
        description=f"`{_asof(snapshot):%Y-%m-%d %H:%M} ET`\n{summary}\n\n{detail}",
        color=color,
    )
    card.set_footer(text="AXIS · 5 分钟收盘确认 · 仅作结构观察")
    return card


def _label(draw, x, y, cn, en, size, color=_WHITE, anchor="lm", *, latin=False, width=None):
    font, cjk = _font(size, latin=latin)
    text = cn if cjk else en
    if width and (length := font.getlength(text)) > width:
        font, _ = _font(int(size * width / length), latin=latin)
    draw.text((x, y), text, font=font, anchor=anchor, fill=color)


def _number(draw, x, y, text, size, color=_WHITE, anchor="lm", *, width=None):
    _label(draw, x, y, text, text, size, color, anchor, latin=True, width=width)


def _rows(snap: dict) -> list[dict]:
    end = _asof(snap).strftime("%H:%M")
    rows = [
        bar
        for bar in snap.get("bars", [])
        if "09:30" < bar["time"] <= end and int(bar["time"][-2:]) % 5 == 0
    ]
    return rows[-30:]


def _draw_panel(draw: ImageDraw.ImageDraw, y: int, symbol: str, snap: dict) -> None:
    _number(draw, 30, y + 42, symbol, 46)
    rows = _rows(snap) if snap else []
    if not rows:
        _label(draw, 460, y + 199, _MISSING, "No completed bars", 35, _GREY, "mm")
        return

    side = snap.get("bias", snap.get("side"))
    color = {1: _UP, -1: _DOWN}.get(side, _WHITE)
    state = snap.get("mid_state")
    name = snap["headline"].removeprefix(f"{state}，")
    _label(draw, 163, y + 43, name, snap["regime"].upper(), 34, color, width=353)
    gap = snap.get("gap")
    if gap and snap.get("gap_low") is not None and snap.get("gap_high") is not None:
        bounds = f"{_quote(snap['gap_low'])}–{_quote(snap['gap_high'])}"
        _number(draw, 890, y + 43, bounds, 32, _GOLD, "rm", width=224)
        cn, en = ("向上跳空", "Gap up") if gap > 0 else ("向下跳空", "Gap down")
        _label(draw, 649, y + 43, cn, en, 28, _GOLD, "rm")
    else:
        cn, en = ("无缺口", "No gap") if gap == 0 else ("缺前日行情", "No prior data")
        _label(draw, 890, y + 43, cn, en, 30, _GREY, "rm")

    left, right, top, bottom = 30, 588, y + 86, y + 350
    opening = snap.get("opening_low") is not None and snap.get("opening_high") is not None
    key = "opening" if opening else "k1"
    upper, lower = snap.get(f"{key}_high"), snap.get(f"{key}_low")
    levels = [
        (upper, "区间高" if opening else "首根高", "OR H" if opening else "K1 H", _MINT),
        (lower, "区间低" if opening else "首根低", "OR L" if opening else "K1 L", _MINT),
        (snap.get("prev_high"), "昨高", "PD H", _GREY),
        (snap.get("prev_low"), "昨低", "PD L", _GREY),
        (snap.get("mid"), "中点", "Mid", _GOLD),
        (rows[-1]["close"], "收盘", "Last", _WHITE),
    ]
    levels = sorted((v for v in levels if v[0] is not None), reverse=True)
    # Scale to the visible candles. Remote levels get edge arrows, not invented prices.
    lo, hi = min(b["low"] for b in rows), max(b["high"] for b in rows)
    pad = max(hi - lo, 0.05) * 0.20
    lo -= pad
    hi += pad

    def y_of(price: float) -> int:
        return round(bottom - (price - lo) / (hi - lo) * (bottom - top))

    for low, high, fill in [
        (lower, upper, "#103029"),
        (snap.get("gap_low"), snap.get("gap_high"), "#362f1c"),
    ]:
        if low is not None and high is not None and low <= hi and high >= lo:
            draw.rectangle((left, y_of(min(hi, high)), right, y_of(max(lo, low))), fill)

    # Space the tags independently of their actual price positions.
    tag = top - 44
    for i, (value, cn, en, ink) in enumerate(levels):
        actual = y_of(value)
        tag = min(bottom - (len(levels) - i - 1) * 44, max(tag + 44, actual))
        if lo <= value <= hi:
            for x in range(left, right - 9, 19):
                draw.line((x, actual, x + 9, actual), ink, 2)
            draw.line((right, actual, 620, tag, 641, tag), ink, 2)
        else:
            dy = 9 if value > hi else -9
            draw.polygon([(624, tag + dy), (635, tag - dy), (646, tag + dy)], ink)
        _label(draw, 655, tag, cn, en, 30, ink)
        _number(draw, 890, tag, _quote(value), 34, ink, "rm", width=132)

    pitch = min(135, (right - left - 86) / max(1, len(rows) - 1))
    half = round(min(25, pitch * 0.31))
    ticks = min(6 if len(rows) <= 6 else 4, len(rows))
    show_time = {round(i * (len(rows) - 1) / max(1, ticks - 1)) for i in range(ticks)}
    for i, bar in enumerate(rows):
        x = round((right + left) / 2 + pitch * (i - (len(rows) - 1) / 2))
        ink = _UP if bar["close"] >= bar["open"] else _DOWN
        draw.line((x, y_of(bar["high"]), x, y_of(bar["low"])), ink, 4)
        a, b = sorted((y_of(bar["open"]), y_of(bar["close"])))
        draw.rectangle((x - half, a, x + half, max(b, a + 3)), ink)
        if i in show_time:
            _number(draw, x, y + 393, bar["time"], 28, _GREY, "mm", width=84)
    if gap and state:
        _label(draw, 890, y + 393, state, "Gap midpoint", 30, _GOLD, "rm", width=262)


def opening_chart(snapshots: dict[str, dict], *, replay: bool = False) -> bytes:
    """Render up to the last 30 completed five-minute bars per instrument."""
    at, data = _current(snapshots)
    header, panel, footer = 91, 423, 74
    bottom = header + panel * len(ACTIVE_ETFS)
    baseline = bottom + footer // 2
    image = Image.new("RGB", (920, bottom + footer), _BG)
    draw = ImageDraw.Draw(image)
    _number(draw, 30, 47, "AXIS", 44, _MINT)
    _label(draw, 166, 47, "5 分钟", "5 MIN", 32, _WHITE)
    if replay:
        _label(draw, 485, 47, "历史回放", "REPLAY", 30, _GOLD, "rm")
    if at:
        _number(draw, 890, 47, f"{at:%Y-%m-%d   %H:%M} ET", 33, _WHITE, "rm")
    for i, symbol in enumerate(ACTIVE_ETFS):
        top = header + i * panel
        draw.line((30, top, 890, top), _GRID, 3)
        _draw_panel(draw, top, symbol, data.get(symbol, {}))
    draw.line((30, bottom, 890, bottom), _GRID, 3)
    if at and at.hour < 10:
        _label(draw, 30, baseline, "首根区间 09:30–09:35", "K1 09:30–09:35", 29, _MINT)
    else:
        _label(draw, 30, baseline, "开盘区间 09:30–10:00", "Opening 09:30–10:00", 29, _MINT)
    _label(draw, 453, baseline, "缺口与中点", "Gap / Mid", 29, _GOLD, "mm")
    _label(draw, 890, baseline, "▲ ▼  图外价位", "Arrows: off scale", 29, _GREY, "rm")
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()
