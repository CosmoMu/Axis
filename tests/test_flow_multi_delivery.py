"""Offline private channel delivery across the full daily breakout universe."""

from copy import deepcopy
from datetime import datetime, timedelta

import pytest

from app.bot.flow_delivery import (
    TRACKER,
    option_room,
    plan_card,
    tracking_card,
    trend_daily_card,
    trend_trade_card,
)
from app.bot.flow_etf_cards import publish_etf
from app.services.flow import EQUITY_RULE, ETF_RULE, signal_data
from app.services.flow_etf import marker
from app.services.flow_strategy import Signal
from app.services.flow_universe import ACTIVE_ETFS, ACTIVE_SYMBOLS, session_symbols
from app.services.trading_calendar import ET

START = datetime(2026, 12, 18, 10, 37, tzinfo=ET)
DUE = START + timedelta(minutes=2)
DAY = START.date()
WATCH = {"live_since": START.isoformat(), "equity_since": START.isoformat()}
HOT = tuple(f"HOT{letter}" for letter in "ABCDEFGHIJKLMNO")
SYMBOLS = ACTIVE_SYMBOLS + HOT


def _warning(symbol):
    return dict(
        symbol=symbol,
        live=True,
        side="PUT",
        ts=START.isoformat(),
        due=DUE.isoformat(),
        status="pending",
        price=99.8,
        level=100,
        rvol=1.6,
        vwap=101,
        bias15="空",
        high15=102,
        low15=99,
    )


def _trade(symbol):
    return dict(
        symbol=symbol,
        entry_rule=ETF_RULE if symbol in ACTIVE_ETFS else EQUITY_RULE,
        contract=f"{symbol} 12/21 100P",
        entry_at=DUE.isoformat(),
        entry=2.0,
        signal=signal_data(Signal("trend", DUE, "PUT", 99.7, 101, 98, 15, "突破")),
        etf_trigger=START.isoformat(),
        breakout_level=100,
        rvol=1.6,
    )


def _book(trades):
    return dict(
        delivery="channels",
        trades=trades,
        receipts={f"entry{i}": i + 1 for i in range(len(trades))},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["official", "blocked", "unpriced", "expired", "failed"])
async def test_original_room_and_receipt_survive_retries_and_hot_list_changes(status):
    events = [_warning(symbol) for symbol in SYMBOLS]
    state = {"etf_watch": dict(WATCH, events=events), "receipts": {}}
    calls = []

    async def send(room, key, card, *, slot, silent=False):
        calls.append((room, key, slot, silent, card))
        state["receipts"].setdefault(key, len(calls))
        state["receipts"][key + "_slot"] = slot

    with session_symbols(HOT):
        await publish_etf(state, send, lambda: START)
        await publish_etf(state, send, lambda: START)
    assert len(calls) == 27
    for item in events:
        item.update(status=status, close=100.2, option={"contract": "PRIVATE"})
    await publish_etf(state, send, lambda: DUE)
    await publish_etf(deepcopy(state), send, lambda: DUE)
    assert len(calls) == 54
    for item, first, edit in zip(events, calls[:27], calls[27:], strict=True):
        etf = item["symbol"] in ACTIVE_ETFS
        room = "flow_market" if etf else "flow_radar"
        assert first[:4] == (room, marker(item), "pending", False)
        assert edit[:4] == (room, marker(item), status, True)
        assert ("个股多周期突破" in first[4].footer.text) is not etf
        assert "3 分钟收盘" in first[4].description
        assert "PRIVATE" not in str(edit[4].to_dict())
        assert ("交易信号" in edit[4].description) == (status == "official")
        assert option_room(item["symbol"]) == TRACKER


def test_stock_entry_adjustment_and_close_retain_the_confirmed_rule():
    trade = _trade(HOT[-1])
    entry = trend_trade_card(trade, shared=True)
    assert "10:37 预警 · 跌破 $100.00" in entry.fields[0].value
    assert "10:39 确认 $99.70" in entry.fields[0].value
    event = dict(
        at=DUE.isoformat(),
        action="TP1",
        qty=1,
        remaining=1,
        basis=2,
        price=2.4,
        sl=2,
    )
    adjust = plan_card(trade, event, trend=True, shared=True)
    trade.update(reason="TIME", exit_at=(DUE + timedelta(minutes=15)).isoformat(), exit=2.5)
    end = trend_trade_card(trade, closed=True)
    assert trend_trade_card(trade).to_dict() == entry.to_dict()
    for card in (entry, adjust, end):
        assert card.fields[0].name == "个股多周期突破"
        assert "ETF" not in str(card.to_dict())
    assert "+25.00%" in end.description


def test_tracker_and_close_distinguish_equities_etfs_and_pre_switch_signals():
    trades = [
        _trade("SPY"),
        _trade("AMD"),
        dict(_trade("NVDA"), entry_rule="volume_cost_v1"),
        dict(_trade("META"), etf_shadow=True),
        dict(_trade("TSLA"), missed_entry=True),
    ]
    book = _book(trades)
    state = {"trend": book, "etf_watch": WATCH}
    tracker = tracking_card(DAY, state, {}, DUE, {})
    assert len(tracker.fields) == 3
    for field, strategy in zip(
        tracker.fields, ("ETF 多周期突破", "个股多周期突破", "区间突破动量"), strict=True
    ):
        assert field.name.startswith(strategy)
        assert f"**{strategy}**　跟踪中 **1**" in tracker.description
    for trade in trades:
        trade.update(exit=2.5, exit_at=(DUE + timedelta(minutes=15)).isoformat())
    end = tracking_card(DAY, state, {}, DUE, {})
    assert end.description.count("已结束 **1**") == 3
    summary = trend_daily_card(DAY, book, watch=WATCH)
    assert "已计 3 笔" in summary.description and "区间突破动量" in summary.title
    etf, equity, legacy, coverage = summary.fields
    assert "ETF 多周期突破" in etf.name and "SPY" in etf.value
    assert "个股多周期突破" in equity.name and "AMD" in equity.value
    assert "区间突破动量" in legacy.name and "NVDA" in legacy.value
    assert "未投递入场 1 笔" in coverage.value
    assert "META" not in str(summary.to_dict()) and "TSLA" not in str(summary.to_dict())


def test_no_signal_day_after_switch_omits_unused_legacy_labels():
    book = _book([dict(_trade("MU"), etf_shadow=True)])
    tracker = tracking_card(DAY, {"trend": book, "etf_watch": WATCH}, {}, DUE, {})
    assert tracker.description.count("跟踪中 **0**") == 2
    assert "ETF 多周期突破" in tracker.description and "个股多周期突破" in tracker.description
    assert "区间突破动量" not in tracker.description and "开盘首破" not in tracker.description
    summary = trend_daily_card(DAY, book, watch=WATCH)
    assert summary.title == "多周期突破 · 收盘" and "已计 0 笔" in summary.description


def test_pre_switch_daily_receipt_keeps_original_field_names():
    etf = dict(_trade("QQQ"), exit=2.5, exit_at=(DUE + timedelta(minutes=10)).isoformat())
    old = dict(etf, symbol="AMD", contract="AMD 12/21 100P", entry_rule="volume_cost_v1")
    summary = trend_daily_card(DAY, _book([etf, old]), watch={"live_since": START.isoformat()})
    assert summary.title == "区间突破动量 + 多周期突破 · 收盘"
    assert [field.name for field in summary.fields] == [
        "🧭 多周期突破",
        "🎯 个股期权",
        "行情与筛选",
    ]


def test_full_universe_and_daily_limits_keep_every_contract_within_one_embed():
    trades = [_trade(symbol) for symbol in SYMBOLS]
    with session_symbols(HOT):
        tracker = tracking_card(DAY, {"trend": _book(trades), "etf_watch": WATCH}, {}, DUE, {})
    assert "**个股多周期突破**　跟踪中 **25**" in tracker.description
    assert "**ETF 多周期突破**　跟踪中 **2**" in tracker.description
    for trade in trades:
        assert sum(field.value.count(trade["contract"]) for field in tracker.fields) == 1
    closed = [
        dict(
            trade,
            contract=f"{trade['symbol']} 12/21 {10000 + i}.5P",
            entry=1234.56,
            exit=9876.54,
            exit_at=(DUE + timedelta(minutes=15)).isoformat(),
        )
        for i in range(3)
        for trade in trades
    ]
    summary = trend_daily_card(DAY, _book(closed), watch=WATCH)
    assert "已计 81 笔" in summary.description
    for trade in closed:
        assert sum(field.value.count(trade["contract"]) for field in summary.fields) == 1
    for card in (tracker, summary):
        assert len(card.fields) <= 25 and len(card) < 6000
        assert all(len(field.value) <= 1024 for field in card.fields)
