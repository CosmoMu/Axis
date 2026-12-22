"""Offline delivery checks for ETF warnings and the shared tracking channel."""

from copy import deepcopy
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from app.bot.flow_delivery import (
    daily_card,
    find_delivery,
    plan_card,
    quote_change,
    tracking_card,
    trade_card,
    trend_daily_card,
    trend_trade_card,
)
from app.bot.flow_etf_cards import publish_etf
from app.services.flow import EQUITY_RULE, ETF_RULE, signal_data
from app.services.flow_etf import marker
from app.services.flow_strategy import Signal
from app.services.trading_calendar import ET

TRIGGER = datetime(2026, 12, 16, 13, 37, tzinfo=ET)
DUE = TRIGGER + timedelta(minutes=2)
DAY = DUE.date()


def _alert(**overrides):
    return {
        "live": True,
        "symbol": "QQQ",
        "side": "CALL",
        "ts": TRIGGER.isoformat(),
        "due": DUE.isoformat(),
        "price": 634.53,
        "level": 634.23,
        "rvol": 2.09,
        "vwap": 633.3,
        "bias15": "多",
        "low15": 632.30,
        "high15": 635.70,
        "status": "pending",
        **overrides,
    }


def _trade(**overrides):
    return {
        "symbol": "QQQ",
        "contract": "QQQ 12/17 640C",
        "entry_rule": ETF_RULE,
        "entry_at": (DUE + timedelta(seconds=7)).isoformat(),
        "entry": 3.37,
        "etf_trigger": TRIGGER.isoformat(),
        "breakout_level": 634.23,
        "rvol": 2.09,
        "signal": signal_data(Signal("trend", DUE, "CALL", 635.5, 633, 639, 15, "ETF")),
        **overrides,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "message"),
    [
        ("official", "交易信号"),
        ("failed", "跌回"),
        ("blocked", "风控条件"),
        ("unpriced", "未筛到合格"),
        ("expired", "过时"),
    ],
)
async def test_live_warning_is_only_edited_once_across_retries(status, message):
    item = _alert()
    key = marker(item)
    state = {"etf_watch": {"events": [item]}, "receipts": {}}
    calls = []

    async def send(room, receipt, card, *, slot, silent=False):
        assert room == "flow_market" and receipt == key
        calls.append((card, slot, silent))
        state["receipts"].update({receipt: 101, receipt + "_slot": slot})

    await publish_etf(state, send, lambda: TRIGGER)
    await publish_etf(state, send, lambda: TRIGGER)
    assert len(calls) == 1 and calls[0][1:] == ("pending", False)
    assert "预警不代表入场" in calls[0][0].footer.text
    item.update(close=634.10 if status == "failed" else 635.50)
    for interim in ("sending", "confirmed"):
        item.update(status=interim, option={"contract": "HIDDEN", "ask": 3.37, "bid": 3.36})
        await publish_etf(state, send, lambda: DUE)
        assert len(calls) == 1
    item["status"] = status
    await publish_etf(state, send, lambda: DUE)
    await publish_etf(deepcopy(state), send, lambda: DUE)
    assert len(calls) == 2 and calls[1][1:] == (status, True)
    card = calls[1][0]
    assert message in card.description
    assert "HIDDEN" not in str(card.to_dict())
    if status == "official":
        assert card.title.endswith("已确认")
        assert "非正式" not in card.footer.text


@pytest.mark.asyncio
@pytest.mark.parametrize("receipt", [None, 0, -1, True, "deleted"])
async def test_no_standalone_confirmation_when_warning_is_missing(receipt):
    item = _alert(status="official")
    state = {"etf_watch": {"events": [item]}, "receipts": {marker(item): receipt}}
    send = AsyncMock()
    await publish_etf(state, send, lambda: DUE)
    send.assert_not_awaited()


def test_live_entry_add_and_exit_keep_the_same_rule_and_original_prices():
    trade = _trade(plan={"qty": 1, "basis": 3.37, "sl": 2.69})
    original = trend_trade_card(trade, shared=True)
    assert original.title == "入场 · QQQ 12/17 640C"
    detail = original.fields[0].value
    assert "13:37 预警" in detail and "13:39" in detail and "2.09 倍" in detail
    assert "突破 $634.23" in detail and "确认 $635.50" in detail
    event = dict(
        at=(DUE + timedelta(minutes=1)).isoformat(),
        action="ADD",
        price=3.50,
        qty=1,
        basis=3.435,
        remaining=2,
        sl=3.10,
    )
    add = plan_card(trade, event, trend=True, shared=True)
    trade["plan"].update(basis=3.435, sl=3.10)
    trade.update(exit_at=(DUE + timedelta(minutes=15)).isoformat(), reason="TIME", exit=3.70)
    end = trend_trade_card(trade, closed=True)
    assert trend_trade_card(trade).to_dict() == original.to_dict()
    for card in (original, add, end):
        assert card.fields[0].name == "多周期突破"
        assert "仅行情提醒" in card.footer.text
        assert "行情参考价与策略计划数量均不代表实际成交" in card.footer.text
        assert "成交" not in card.description and "成交" not in card.fields[0].value
    old = _trade(entry_rule="volume_cost_v1")
    assert trend_trade_card(old).fields[0].name == "区间突破动量"
    assert trade_card(old).fields[0].name == "开盘首破"


@pytest.mark.asyncio
@pytest.mark.parametrize("rule,symbol", [(ETF_RULE, "QQQ"), (EQUITY_RULE, "MSFT")])
async def test_reference_cards_keep_old_receipts_and_hide_private_execution(rule, symbol):
    trade = _trade(
        symbol=symbol,
        contract=f"{symbol} 12/17 640C",
        entry_rule=rule,
        plan=dict(qty=2, remaining=2, basis=3.37, sl=2.69),
        account_ref="private-account",
        average_fill_price=3.1234,
        broker_order_id="private-order",
    )
    book = dict(delivery="channels", trades=[trade], receipts={"entry0": 42})
    cards = [
        trend_trade_card(trade),
        tracking_card(DAY, {"trend": book}, {}, DUE, {}),
    ]
    for action in ("ADD", "TP1", "TP2"):
        event = dict(
            action=action,
            at=(DUE + timedelta(minutes=1)).isoformat(),
            price=3.50,
            qty=1,
            remaining=1,
            basis=3.435,
            sl=3.10,
        )
        cards.append(plan_card(trade, event, trend=True, shared=False))
    trade.update(reason="TIME", exit_at=(DUE + timedelta(minutes=15)).isoformat(), exit=3.70)
    cards.append(trend_trade_card(trade, closed=True))
    assert all("行情参考价与策略计划数量均不代表实际成交" in c.footer.text for c in cards)
    daily = trend_daily_card(DAY, book)
    assert "参考价涨跌不代表实际成交或收益" in daily.footer.text
    assert "$3.37 → $3.70" in daily.fields[0].value
    channel = MagicMock(spec=discord.TextChannel)
    channel.guild = SimpleNamespace(me=SimpleNamespace(id=10))
    for card in [*cards, daily]:
        rendered = str(card.to_dict())
        assert all(
            label not in rendered
            for label in (
                "未向券商",
                "private-account",
                "private-order",
                "3.1234",
                "成交均价",
            )
        )
        historical = card.copy().set_footer(text="AXIS · 旧版提示")
        channel.history.return_value.__aiter__.return_value = [
            SimpleNamespace(id=42, author=channel.guild.me, embeds=[historical])
        ]
        assert (await find_delivery(channel, card)).id == 42


def test_signal_context_is_preserved_without_repeating_the_volume_ratio():
    trade = _trade(selection_note="突破量 2.09 倍 · 价差 0.3%")
    trade["signal"]["reason"] = (
        "13:37 放量上破 $634.23 · 70 分\n15 分钟偏向 · 多 · 5 分钟方向延续 · 3 分钟收盘确认"
    )
    detail = trend_trade_card(trade).fields[0].value
    assert "2026-12-16 13:37 放量上破 $634.23 · 70 分" in detail
    assert "15 分钟偏向 · 多" in detail and "13:39 确认" in detail
    assert detail.count("2.09 倍") == 1


@pytest.mark.parametrize("flag", ["etf_shadow", "opening_shadow"])
def test_shadows_never_render_or_count_even_if_they_have_delivery_receipts(flag):
    shadow = _trade(**{flag: True}, contract="HIDDEN", exit=9, exit_at=DUE.isoformat())
    assert quote_change(shadow) is None
    for render in (trade_card, trend_trade_card):
        with pytest.raises(ValueError, match="Shadow"):
            render(shadow)
    with pytest.raises(ValueError, match="Shadow"):
        plan_card(shadow, {}, trend=True, shared=False)
    state = {"trades": [shadow, dict(shadow)], "receipts": {"entry0": 42}}
    for card in (daily_card(DAY, state), trend_daily_card(DAY, state)):
        assert "已计 0 笔" in card.description
        assert "未投递入场 0 笔" in card.fields[-1].value
        assert "HIDDEN" not in str(card.to_dict())


def test_new_and_legacy_signals_are_grouped_independently_in_the_same_ledger():
    live = _trade()
    legacy = _trade(entry_rule="volume_cost_v1", contract="SPY 12/17 700C", symbol="SPY")
    hidden = _trade(etf_shadow=True, contract="HIDDEN")
    trend = dict(
        delivery="channels",
        trades=[live, legacy, hidden],
        receipts={"entry0": 42, "entry1": 43, "entry2": 44},
    )
    state = {
        "trend": trend,
        "trades": [dict(hidden, opening_shadow=True)],
        "receipts": {"entry0": 42},
    }
    active = tracking_card(DAY, state, {}, DUE, {})
    assert "**多周期突破**　跟踪中 **1**" in active.description
    assert "**区间突破动量**　跟踪中 **1**" in active.description
    assert len(active.fields) == 2
    assert active.fields[0].name.startswith("多周期突破 · QQQ")
    assert active.fields[1].name.startswith("区间突破动量 · SPY")
    for trade in trend["trades"]:
        trade.update(exit=3.70, exit_at=(DUE + timedelta(minutes=15)).isoformat())
    summary = trend_daily_card(DAY, trend)
    assert "多周期突破" in summary.title and "区间突破动量" in summary.title
    assert "已计 2 笔" in summary.description
    assert "多周期突破" in summary.fields[0].name and "QQQ" in summary.fields[0].value
    assert "SPY" in summary.fields[1].value
    assert "HIDDEN" not in str(summary.to_dict())
    ended = tracking_card(DAY, state, {}, DUE, {})
    assert "**多周期突破**　跟踪中 **0**　已结束 **1**" in ended.description
