"""Offline mobile card examples for the SPY closing window."""

from copy import deepcopy

import pytest

from app.bot.flow_lotto_card import lotto_card

_WINDOW = {
    "start": "2026-12-16T15:45:00-05:00",
    "cutoff": "2026-12-16T15:54:00-05:00",
    "finish": "2026-12-16T15:58:00-05:00",
}
_WATCH = {
    **_WINDOW,
    "phase": "watch",
    "side": "CALL",
    "contract": "SPY 12/16 697C",
    "level": 697.015,
    "spot": 696.71,
    "vwap": 696.11,
    "rvol": 0.85,
    "asof": _WINDOW["start"],
    "ask": 0.43,
    "quote_at": "2026-12-16T15:45:06-05:00",
}
_TRACK = {
    **_WATCH,
    "phase": "active",
    "asof": "2026-12-16T15:51:00-05:00",
    "entry": 0.50,
    "entry_at": "2026-12-16T15:48:09-05:00",
    "bid": 0.61,
    "quote_at": "2026-12-16T15:51:05-05:00",
    "sl": 0.5355,
    "tp1": True,
    "peak": 0.63,
}


@pytest.mark.parametrize("side,view,condition", [("CALL", "看涨", "上方"), ("PUT", "看跌", "下方")])
def test_daily_candidate_is_not_an_entry(side, view, condition):
    item = _WATCH | {"side": side, "contract": f"SPY 12/16 697{side[0]}"}
    original = deepcopy(item)
    card = lotto_card(item)
    assert item == original and lotto_card(original).to_dict() == card.to_dict()
    assert f"SPY LOTTO · 0DTE · {view} · 待确认" == card.title
    assert item["contract"] in card.description
    assert "尚未触发" in card.description and "$0.43" in card.description
    assert "每张权利金 $43.00" in card.description
    assert "确认卖一" not in card.description
    assert "15:54 ET（含）" in card.fields[0].name
    assert "$697.015" in card.fields[0].value and f"VWAP {condition}" in card.fields[0].value
    assert "前 20 分钟均量" in card.fields[0].value
    assert "量比 0.85 倍" in card.fields[1].value and "不加仓" in card.fields[1].value


def test_entry_shows_timestamped_price_change_and_updated_sl_only():
    card = lotto_card(_TRACK)
    assert "跟踪中" in card.title
    assert "15:48:09 ET 确认卖一 **$0.50**" in card.description
    assert "每张权利金 $50.00" in card.description
    assert "确认时 15:48 ET · SPY" in card.fields[1].name
    assert "15:51:05 ET 买一 **$0.61**" in card.description
    assert "+22.00%" in card.description and "$0.43" not in card.description
    assert "$0.5355" in card.fields[0].value and "$0.63" in card.fields[0].value
    assert "+20% 已达" in card.fields[0].value and "+40% 结束" in card.fields[0].value
    assert "15:58 ET" in card.fields[1].value


@pytest.mark.parametrize(
    "bid,stamp", [(None, None), (0, None), (0.52, None), (0.55, _WINDOW["start"])]
)
def test_absent_or_preentry_bid_cannot_generate_a_return(bid, stamp):
    item = _TRACK | {"phase": "closed", "bid": bid, "quote_at": stamp, "reason": "跟踪到时"}
    card = lotto_card(item)
    assert "不计报价涨跌" in card.description and "%" not in card.description
    assert "跟踪到时" in card.description and "跟踪结束" in card.title
    assert "结束跟踪" not in str(card.fields)


def test_closed_quote_never_claims_a_fill():
    card = lotto_card(_TRACK | {"phase": "closed", "bid": 0.36, "reason": "触及 SL"})
    assert "-28.00%" in card.description and "触及 SL" in card.description
    assert "成交价" not in card.description and "收益" not in card.description


def test_no_quote_or_contract_is_invented():
    waiting = lotto_card(_WATCH | {"ask": None, "contract": None})
    assert "暂无合格卖一" in waiting.description and "$" not in waiting.description
    skipped = lotto_card(_WINDOW | {"phase": "skip", "reason": "缺少分钟线"})
    assert "观望" in skipped.title and "缺少分钟线" in skipped.description
    assert not skipped.fields and "$" not in skipped.description


@pytest.mark.parametrize("phase", ["watch", "active", "closed", "skip"])
def test_date_in_body_not_footer_and_disclosure_in_every_state(phase):
    card = lotto_card(_TRACK | {"phase": phase})
    if phase in ("active", "closed"):
        assert "突破确认 · `2026-12-16 15:48 ET`" in card.description
    else:
        assert "尾盘观察 · `2026-12-16 15:45 ET`" in card.description
    assert "未接入 MOC 失衡数据" in card.footer.text
    assert "不下单" in card.footer.text and "损失全部权利金" in card.footer.text
    assert len(card) < 480


def test_early_close_both_trigger_deadlines_adapt_and_use_eastern_time():
    item = _WATCH | {
        "start": "2026-11-27T17:45:00+00:00",
        "cutoff": "2026-11-27T17:54:00+00:00",
        "finish": "2026-11-27T17:58:00+00:00",
        "quote_at": "2026-11-27T17:45:05+00:00",
        "asof": "2026-11-27T17:45:00+00:00",
        "contract": "SPY 11/27 697C",
    }
    card = lotto_card(item)
    assert "2026-11-27 12:45 ET" in card.description and "12:45:05 ET" in card.description
    assert "12:54 ET" in card.fields[0].name and "12:58 ET" in card.fields[1].value
