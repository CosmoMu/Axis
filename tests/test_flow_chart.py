from dataclasses import replace
from datetime import datetime, timedelta
from io import BytesIO

import pytest
from PIL import Image

from app.bot import flow_chart
from app.services.flow_strategy import Bar, Signal
from app.services.trading_calendar import ET


def _minutes() -> list[Bar]:
    ts = datetime(2026, 12, 11, 9, 31, tzinfo=ET)
    return [
        Bar(ts + timedelta(minutes=i), 100 + i, 102 + i, 99 + i, 101 + i, i + 1) for i in range(60)
    ]


def _signal(row: Bar, direction: str = "CALL") -> Signal:
    sign = 1 if direction == "CALL" else -1
    return Signal(
        "vwap", row.ts, direction, row.close, row.close - sign, row.close + 2 * sign, 15, ""
    )


@pytest.mark.parametrize("direction", ["CALL", "PUT"])
def test_signal_only_png_ignores_other_sessions_premarket_and_future(direction):
    bars = _minutes()
    signal = _signal(bars[-1], direction)
    png = flow_chart.render_flow_chart("NVDA", bars, signal)
    with Image.open(BytesIO(png)) as image:
        assert image.format == "PNG"
        assert image.size == (1280, 850)
        image.verify()
    extra = [
        replace(bars[0], ts=bars[0].ts - timedelta(days=1)),
        replace(bars[0], ts=bars[0].ts - timedelta(minutes=1)),
        *bars,
        replace(bars[-1], ts=signal.ts + timedelta(minutes=1), high=900),
    ]
    assert flow_chart.render_flow_chart("US.NVDA", extra, signal) == png


def test_chart_uses_session_vwap_even_when_display_window_rolls():
    bars = _minutes()
    rows, vwaps = flow_chart._context(bars, _signal(bars[-1]))
    assert rows == bars[-48:]
    assert len(vwaps) == len(rows)
    for i, vwap in enumerate(vwaps, start=13):
        session = bars[:i]
        expected = sum((b.high + b.low + b.close) * b.volume for b in session)
        assert vwap == pytest.approx(expected / (3 * sum(b.volume for b in session)))
    _, partial = flow_chart._context(rows, _signal(rows[-1]))
    assert partial == [None] * len(rows)


def test_chart_rejects_inconsistent_data():
    bars = _minutes()
    signal = _signal(bars[-1])
    for invalid in (
        bars[:-1],
        bars[:3] + bars[4:],
        bars[:3] + bars[2:],
        bars[:-1] + [replace(bars[-1], close=float("nan"))],
    ):
        with pytest.raises(ValueError):
            flow_chart.render_flow_chart("SPY", invalid, signal)
    with pytest.raises(ValueError):
        flow_chart.render_flow_chart("SPY", bars, replace(signal, stop=float("nan")))


def test_chart_without_chinese_fonts_or_volume(monkeypatch):
    monkeypatch.setattr(flow_chart, "_CJK_FONTS", ())
    flow_chart._font.cache_clear()
    try:
        row = replace(_minutes()[0], volume=0)
        assert flow_chart._context([row], _signal(row))[1] == [None]
        assert flow_chart.render_flow_chart("AMD", [row], _signal(row)).startswith(b"\x89PNG")
    finally:
        flow_chart._font.cache_clear()
