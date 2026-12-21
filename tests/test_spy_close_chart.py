from dataclasses import replace
from datetime import datetime, timedelta
from io import BytesIO
from types import SimpleNamespace

import pytest
from PIL import Image, ImageColor

from app.bot import spy_close_chart as chart
from app.market_intelligence.gex_explorer.engine import build_gex_snapshot
from app.market_intelligence.gex_explorer.models import GexOptionContract, OptionSide
from app.services.trading_calendar import ET


def _snapshot(values, *, spot=726.48):
    now = datetime(2026, 12, 18, 14, 45, tzinfo=ET)
    contracts = tuple(
        GexOptionContract(
            f"SPY-{strike}-{side}",
            now.date(),
            strike,
            side,
            1 + max(value if side == OptionSide.CALL else -value, 0),
            gamma=0.10,
        )
        for strike, value in values.items()
        for side in OptionSide
    )
    return build_gex_snapshot("SPY", spot, contracts, now)


def test_real_strikes_only_and_window_centered_on_spot():
    snapshot = _snapshot({i: i - 727 for i in range(710, 750) if i != 722})
    assert [p.strike for p in chart._window(snapshot)] == [n for n in range(718, 734) if n != 722]
    assert chart._window(replace(snapshot, spot=749.5))[-1].strike == 749


def test_peak_sign_and_symmetric_scale_with_overlapping_price_markers():
    snapshot = _snapshot({725: 2000, 726: 0, 727: -1000}, spot=726)
    png = chart.render(snapshot, 726, 725.75, 726.25)
    with Image.open(BytesIO(png)) as image:
        assert image.format == "PNG"
        assert image.size == (1200, 760)
        cx = (chart._LEFT + chart._RIGHT) // 2
        step = (chart._RIGHT - chart._LEFT) // 3
        for x, dy, color in (
            (cx - step, -90, chart._GREEN),
            (cx + step, 48, chart._RED),
            (cx, -chart._HALF, chart._GOLD),
            (cx, chart._HALF + 16, chart._WHITE),
        ):
            assert image.getpixel((x, chart._ZERO + dy)) == ImageColor.getrgb(color)
        assert image.getpixel((cx + step, chart._ZERO + 90)) != ImageColor.getrgb(chart._RED)


@pytest.mark.parametrize("values", [{727: 0}, {725: 1, 726: -100_000_000}, {726: -1, 727: 2}])
def test_zero_tiny_and_outlier(values):
    snapshot = _snapshot(values)
    png = chart.render(snapshot, 726.49, 722, 733)
    with Image.open(BytesIO(png)) as image:
        image.verify()


def test_dollars_per_one_percent_to_millions():
    assert chart._millions(0) == "0"
    assert chart._millions(2_500_000) == "+2.5"
    assert chart._millions(-3_000_000_000) == "-3,000"
    assert float(chart._millions(-1)) == -0.000001


def test_invalid_or_unrelated_data_rejected():
    snapshot = _snapshot({726: 3, 727: -1})
    for bad in (
        replace(snapshot, ticker="QQQ"),
        replace(snapshot, timestamp_et=snapshot.timestamp_et + timedelta(days=1)),
        replace(snapshot, by_strike=()),
        replace(snapshot, by_strike=(replace(snapshot.by_strike[0], net_gex=float("nan")),)),
    ):
        with pytest.raises(ValueError):
            chart.render(bad, 726, 724, 728)
    with pytest.raises(ValueError):
        chart.render(snapshot, 729, 724, 728)


def _direction(snapshot, bias):
    return SimpleNamespace(
        bias=bias,
        asof=snapshot.timestamp_et,
        until=snapshot.timestamp_et + timedelta(minutes=5),
        low=725.18,
        high=727.20,
    )


@pytest.mark.parametrize(
    "bias,color,tip",
    [
        ("偏多", chart._GREEN, (105, 300)),
        ("偏空", chart._RED, (105, 330)),
        ("中性", chart._NEUTRAL, (111, 315)),
    ],
)
def test_direction_strip_preserves_close_and_gex(bias, color, tip):
    snapshot = _snapshot({725: 2000, 726: 0, 727: -1000})
    args = (snapshot, 726.7, 725.4, 728.0)
    baseline = chart.render(*args)
    png = chart.render(*args, direction=_direction(snapshot, bias))
    with Image.open(BytesIO(baseline)) as base, Image.open(BytesIO(png)) as image:
        gap = chart._DIRECTION_HEIGHT
        assert image.size == (1200, 760 + gap)
        assert image.getpixel(tip) == ImageColor.getrgb(color)
        assert image.crop((0, 0, 1200, 257)).tobytes() == base.crop((0, 0, 1200, 257)).tobytes()
        assert (
            image.crop((0, 257 + gap, 1200, 760 + gap)).tobytes()
            == base.crop((0, 257, 1200, 760)).tobytes()
        )
