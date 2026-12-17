from datetime import datetime, timedelta
from io import BytesIO

import pytest
from PIL import Image, ImageDraw

from app.bot import flow_chart
from app.bot.flow_opening import opening_card, opening_change, opening_chart
from app.services.trading_calendar import ET

START = datetime(2026, 12, 11, 9, 30, tzinfo=ET)


def _snapshot(count: int = 6) -> dict:
    rows = [
        {
            "time": (START + timedelta(minutes=5 * (i + 1))).strftime("%H:%M"),
            "open": 722.38,
            "high": 722.40,
            "low": 722.31,
            "close": 722.39,
        }
        for i in range(count)
    ]
    return {
        "asof": (START + timedelta(minutes=5 * count)).isoformat(),
        "phase": "开盘定性" if count >= 6 else "首根观察",
        "regime": "pending",
        "side": 0,
        "headline": "等待确认",
        "reason": "向上跳空，首根收阳。收盘仍在首根区间内。",
        "up": "站上 722.40",
        "down": "跌破 722.31，再看 722.305",
        "fit": "等待结构确认",
        "gap": 1,
        "mid": 722.305,
        "mid_state": "未触及中点",
        "gap_high": 722.31,
        "gap_low": 722.30,
        "prev_high": 745.95,
        "prev_low": 690.18,
        "k1_high": 722.40,
        "k1_low": 722.31,
        "opening_high": 722.40 if count >= 6 else None,
        "opening_low": 722.31 if count >= 6 else None,
        "price": 722.39,
        "bars": rows,
    }


def test_daily_brief_with_replay_timestamp_and_missing_or_stale_instrument():
    spy = _snapshot()
    data = {"GLD": _snapshot(7), "QQQ": _snapshot(5), "SPY": spy}
    card = opening_card(data, replay=True)
    assert "历史回放" in card.description and "2026-12-11 10:00 ET" in card.description
    assert "历史回放" not in opening_card(data).description
    assert card.image.url == "attachment://opening.png"
    first, second = card.fields
    assert first.name.startswith("SPY · 等待确认") and "$722.39" in first.name
    assert all(spy[key] in first.value for key in ("reason", "up", "down", "fit"))
    assert second.name == "QQQ" and "缺少" in second.value
    assert "GLD" not in str(card.to_dict())
    assert all(not f.inline for f in card.fields)
    assert opening_chart(data) == opening_chart({"SPY": spy})


def test_change_is_a_standalone_transition_with_new_conditions():
    previous = _snapshot()
    current = _snapshot(7) | {"headline": "向下反转", "side": -1, "fit": "观察反转后的跟进"}
    card = opening_change("SPY", current, previous)
    assert "SPY" in card.title and "结构变化" in card.title
    assert "等待确认 → **向下反转**" in card.description
    assert "2026-12-11 10:05 ET" in card.description
    assert all(current[k] in card.description for k in ("reason", "up", "down", "fit"))
    assert not card.image.url


@pytest.mark.parametrize("count", [1, 6, 43])
def test_chart_excludes_future_premarket_incomplete_and_older_than_30_bars(count):
    snapshot = _snapshot(count)
    png = opening_chart({"SPY": snapshot}, replay=True)
    with Image.open(BytesIO(png)) as image:
        assert image.format == "PNG" and image.size == (920, 1011)
        image.verify()
    bars = snapshot["bars"][-30:]
    extra = [
        {**bars[0], "time": "09:30", "low": 1},
        {**bars[0], "time": "09:32", "low": 2},
        *bars,
        {**bars[0], "time": "15:55", "high": 999},
    ]
    assert opening_chart({"SPY": snapshot | {"bars": extra}}, replay=True) == png
    assert opening_chart({"SPY": snapshot}) != png


def test_chart_preserves_half_cent_mid_and_offscreen_prior_extremes(monkeypatch):
    labels = []
    original = ImageDraw.ImageDraw.text

    def capture(self, xy, text, **kwargs):
        labels.append(text)
        return original(self, xy, text, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", capture)
    snapshot = _snapshot()
    png = opening_chart(dict.fromkeys(("SPY", "QQQ", "GLD"), snapshot))
    for label in ("722.305", "745.95", "690.18", "09:35", "10:00"):
        assert labels.count(label) == 2
    assert "GLD" not in labels
    # Bringing both remote levels even farther away must leave the candles unchanged.
    far = snapshot | {"prev_high": 980.34, "prev_low": 400.21}
    other = opening_chart(dict.fromkeys(("SPY", "QQQ", "GLD"), far))
    with Image.open(BytesIO(png)) as before, Image.open(BytesIO(other)) as after:
        area = (0, 0, before.width // 2, before.height)
        assert before.crop(area).tobytes() == after.crop(area).tobytes()


def test_chart_distinguishes_no_gap_from_no_prior_session_without_cjk_fonts(monkeypatch):
    snapshot = _snapshot(1) | dict.fromkeys(
        ("prev_high", "prev_low", "gap", "mid", "gap_low", "gap_high", "mid_state")
    )
    monkeypatch.setattr(flow_chart, "_CJK_FONTS", ())
    flow_chart._font.cache_clear()
    try:
        png = opening_chart({"QQQ": snapshot})
        assert png.startswith(b"\x89PNG")
        assert png != opening_chart({"QQQ": snapshot | {"gap": 0}})
        assert png != opening_chart({})
    finally:
        flow_chart._font.cache_clear()
