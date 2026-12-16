from copy import deepcopy

import pytest

from app.bot.flow_etf_cards import etf_card

_ALERT = {
    "symbol": "QQQ",
    "side": "CALL",
    "ts": "2026-12-16T13:37:00-05:00",
    "price": 634.53,
    "level": 634.23,
    "rvol": 2.09,
    "score": 70,
    "vwap": 633.3,
    "bias15": "多",
    "high15": 635.7,
    "low15": 632.3,
    "due": "2026-12-16T13:39:00-05:00",
    "status": "pending",
}
_OPTION = {"contract": "QQQ 12/17 640C", "bid": 3.36, "ask": 3.37, "qty": 1}


def test_call_alert_prioritizes_confirmation_then_context():
    card = etf_card(_ALERT)
    assert card.colour.value == 0xFFD166
    assert card.title == "QQQ · 看涨 · 待确认"
    assert "向上突破 $634.23" in card.description
    assert "触发 $634.53" in card.description
    assert "2.09 倍" in card.description
    assert "13:39 ET" in card.description
    assert "3 分钟收盘，高于 $634.23" in card.description
    assert "15 分钟 · 多" in card.fields[0].name
    assert "$632.30 – $635.70" in card.fields[0].value
    assert "5 分钟 VWAP $633.30" in card.fields[0].value


def test_put_checks_the_original_breakdown_level():
    item = dict(_ALERT, symbol="SPY", side="PUT", price=634.12, bias15="空")
    card = etf_card(item)
    assert card.title == "SPY · 看跌 · 待确认"
    assert "向下跌破 $634.23" in card.description
    assert "低于 $634.23" in card.description
    failed = etf_card(dict(item, status="failed", close=635.1))
    assert "收回" in failed.description
    assert "$635.10" in failed.description


def test_confirmation_uses_the_frozen_ask_and_spread_as_observation_only():
    item = dict(_ALERT, status="confirmed", close=634.78, option=_OPTION.copy())
    original = deepcopy(item)
    card = etf_card(item)
    assert card.colour.value == 0x56E6AC
    assert "已确认" in card.title
    assert "3 分钟收盘 **$634.78**" in card.description
    assert card.fields[0].name == "QQQ 12/17 640C"
    assert "参考卖一 **$3.37**" in card.fields[0].value
    assert "价差 $0.01" in card.fields[0].value
    assert "非正式入场" in card.footer.text and "不计战绩" in card.footer.text
    assert item == original


@pytest.mark.parametrize(
    ("status", "message"),
    [
        ("failed", "跌回"),
        ("expired", "过时"),
        ("unpriced", "未筛到合格"),
        ("official", "以正式入场卡为准"),
    ],
)
def test_closed_alerts_never_repeat_option_details(status, message):
    card = etf_card(dict(_ALERT, status=status, option=_OPTION))
    assert message in card.description
    assert not card.fields
    assert _OPTION["contract"] not in card.description


@pytest.mark.parametrize("option", [None, dict(_OPTION, bid=None), dict(_OPTION, ask=3.35)])
def test_no_fabricated_quote_on_confirmation(option):
    card = etf_card(dict(_ALERT, status="confirmed", option=option))
    assert "正股已确认" in card.title
    assert "未筛到合格" in card.description
    assert not card.fields


def test_delivery_key_includes_original_trigger_date_and_minute_in_eastern_time():
    card = etf_card(_ALERT)
    assert "2026-12-16 13:37 ET" in card.description
    utc = dict(_ALERT, ts="2026-12-16T18:37:00+00:00", due="2026-12-16T18:39:00+00:00")
    assert etf_card(utc).to_dict() == card.to_dict()
    for stamp in ["2026-12-16T13:38:00-05:00", "2026-12-17T13:37:00-05:00"]:
        assert etf_card(dict(_ALERT, ts=stamp)).description != card.description
