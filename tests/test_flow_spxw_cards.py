"""SPXW is a frozen reference on SPY alerts, never a second trading plan."""

from copy import deepcopy
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import discord
import pytest

from app.bot.flow_delivery import (
    _same_lotto,
    deliver,
    plan_card,
    spxw_line,
    tracking_card,
    trade_card,
    trend_daily_card,
    trend_trade_card,
)
from app.bot.flow_lotto_card import lotto_card
from app.services.flow import ETF_RULE, signal_data
from app.services.flow_strategy import Signal
from app.services.trading_calendar import ET

NOW = datetime(2026, 12, 16, 15, 10, tzinfo=ET)
MATCH = {
    "code": "US.SPXW261217C7000000",
    "contract": "SPXW 12/17 7000C",
    "spy_delta": 0.45,
    "delta": 0.44,
    "bid": 5.1,
    "ask": 5.2,
    "quote_at": "2026-12-16T20:10:04+00:00",
}
FULL = "**SPXW 12/17 7000C** · Δ 近似 0.45 → 0.44\n15:10:04 ET 买一 $5.10 · 卖一 $5.20 · 仅对照"
SHORT = "**SPXW 12/17 7000C** · Δ 近似参考"


def _trade():
    return {
        "symbol": "SPY",
        "contract": "SPY 12/17 700C",
        "code": "US.SPY261217C700000",
        "entry_at": (NOW + timedelta(seconds=5)).isoformat(),
        "entry": 1.00,
        "entry_rule": ETF_RULE,
        "etf_trigger": (NOW - timedelta(minutes=2)).isoformat(),
        "breakout_level": 699.15,
        "rvol": 1.30,
        "signal": signal_data(Signal("trend", NOW, "CALL", 699.50, 698, 702, 15, "ETF")),
        "plan": {"qty": 3, "basis": 1.00, "sl": 0.70, "remaining": 3},
    }


def test_delta_comparison_identifies_spy_and_preserves_original_quote_time():
    assert spxw_line({"symbol": "SPY", "spxw": MATCH}) == FULL
    assert spxw_line({"code": "US.SPY261217C700000", "spxw": MATCH}, compact=True) == SHORT
    assert spxw_line(_trade()) == ""
    for item in (
        {"symbol": "QQQ"},
        {"code": "US.SPYG261217C700000"},
        {"symbol": "SPY", "proxy": True},
        {},
    ):
        assert spxw_line(item | {"spxw": MATCH}) == ""


@pytest.mark.parametrize(
    "match",
    [
        None,
        {},
        MATCH | {"ask": 5.0},
        MATCH | {"quote_at": "invalid"},
        MATCH | {"delta": float("nan")},
        MATCH | {"spy_delta": -0.45},
    ],
)
def test_missing_or_invalid_reference_cannot_obscure_the_spy_alert(match):
    trade = _trade() | {"spxw": match}
    assert spxw_line(trade) == "SPXW 暂无可靠匹配"
    assert spxw_line(trade, compact=True) == ""
    assert "SPY 12/17 700C" in trend_trade_card(trade).title


@pytest.mark.asyncio
async def test_receipt_recovery_after_adjustments_and_exits_uses_original_card():
    trade = _trade() | {"spxw": deepcopy(MATCH)}
    original = deepcopy(trade)
    entry = trend_trade_card(trade)
    assert trade == original and entry.description.endswith(FULL)
    assert entry.title == "入场 · SPY 12/17 700C"
    assert not any("SPXW" in field.value for field in entry.fields)
    assert "SPXW" not in str(trade_card(trade, demo=True).to_dict())
    event = dict(
        at=NOW.isoformat(), qty=1, action="ADD", price=1.10, remaining=4, sl=0.93, basis=1.025
    )
    add = plan_card(trade, event, trend=True, shared=False)
    assert add.description.endswith(SHORT) and "$5.20" not in add.description
    trade["plan"].update(basis=1.025, remaining=4, sl=0.93)
    book = dict(delivery="channels", trades=[trade], receipts={"entry0": 42})
    tracker = tracking_card(NOW.date(), {"trend": book}, {}, NOW, {})
    assert tracker.fields[0].value.endswith(SHORT) and "$5.20" not in tracker.fields[0].value
    trade.update(exit=1.30, exit_at=(NOW + timedelta(minutes=6)).isoformat(), reason="TIME")
    end = trend_trade_card(trade, closed=True)
    assert end.description.endswith(SHORT) and "$5.20" not in end.description
    assert "+30.00%" in end.description
    assert "SPXW" not in str(trend_daily_card(NOW.date(), book).to_dict())
    channel = MagicMock(spec=discord.TextChannel)
    channel.guild.me.id = 123

    async def history(limit):
        yield SimpleNamespace(author=channel.guild.me, embeds=[entry], id=42)

    channel.history = history
    assert (await deliver(channel, trend_trade_card(trade))).id == 42
    channel.send.assert_not_awaited()


def test_lotto_reuses_original_put_reference_until_close_and_keeps_receipt_stamp():
    watch = {
        "start": "2026-12-16T15:45:00-05:00",
        "finish": "2026-12-16T15:58:00-05:00",
        "cutoff": "2026-12-16T15:54:00-05:00",
        "asof": "2026-12-16T15:45:00-05:00",
        "phase": "watch",
        "contract": "SPY 12/16 700P",
        "code": "US.SPY261216P700000",
        "side": "PUT",
        "level": 699.20,
        "spot": 700.08,
        "vwap": 700.30,
        "rvol": 1.0,
        "ask": 0.36,
        "quote_at": "2026-12-16T15:45:05-05:00",
        "spxw": MATCH
        | {
            "contract": "SPXW 12/16 7000P",
            "code": "US.SPXW261216P7000000",
            "spy_delta": -0.45,
            "delta": -0.46,
            "quote_at": "2026-12-16T15:45:06-05:00",
        },
    }
    active = watch | {
        "phase": "active",
        "entry": 0.43,
        "bid": 0.50,
        "sl": 0.35,
        "entry_at": "2026-12-16T15:49:10-05:00",
        "quote_at": "2026-12-16T15:51:09-05:00",
    }
    first, updated = lotto_card(watch), lotto_card(active)
    for card in (first, updated):
        assert "Δ 近似 -0.45 → -0.46" in card.description
        assert "15:45:06 ET 买一 $5.10" in card.description
    assert first.description.endswith("尾盘观察 · `2026-12-16 15:45 ET`")
    assert updated.description.endswith("突破确认 · `2026-12-16 15:49 ET`")
    assert "15:51:09 ET 买一 **$0.50**" in updated.description
    closed = lotto_card(active | {"phase": "closed"})
    assert "SPXW 12/16 7000P" in closed.description and "$5.10" not in closed.description
    skip = lotto_card(watch | {"phase": "skip"})
    assert "SPXW" not in skip.description and _same_lotto(first, skip)
    assert not _same_lotto(first, updated) and _same_lotto(updated, closed)
