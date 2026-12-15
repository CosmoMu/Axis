"""Offline tests for private interval-breakout option cards."""

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import discord
import pytest

from app.bot.flow_delivery import (
    daily_card,
    deliver,
    find_delivery,
    trade_card,
    trend_daily_card,
    trend_trade_card,
)
from app.services.flow import signal_data
from app.services.flow_strategy import Signal
from app.services.trading_calendar import ET

STAMP = datetime(2026, 12, 15, 10, 40, tzinfo=ET)
DAY = STAMP.date()


def sample():
    signal = Signal(
        "trend",
        STAMP,
        "CALL",
        101,
        100,
        102.5,
        15,
        "W1 · 区间突破 · 匹配 85/100（门槛 65）\n收盘突破前 20 分钟边界 100.50",
    )
    return dict(
        symbol="AMD",
        contract="AMD 12/18 100C",
        code="US.AMD261218C100000",
        entry=2.0,
        entry_at=STAMP.replace(second=8).isoformat(),
        signal=signal_data(signal),
    )


def priced(**changes):
    trade = sample()
    trade.update(
        trigger=(STAMP + timedelta(minutes=15)).isoformat(),
        reason="TIME",
        exit_at=(STAMP + timedelta(minutes=15, seconds=11)).isoformat(),
        exit=2.50,
        net=48.00,
    )
    return {**trade, **changes}


def test_trend_trade_leads_with_option_prices_and_net_after_costs_once():
    entry = trend_trade_card(sample())
    assert "模拟入场 · AMD 12/18 100C" in entry.title
    assert "1 张 · 卖一 **$2.00**" in entry.description
    assert "10:40:08" in entry.description and "15 分钟" in entry.description
    assert entry.title.startswith("区间突破动量 · ")
    assert "区间突破动量" not in entry.description
    assert "10:40 触发 · AMD $101.00" in entry.fields[0].name
    assert "标的目标 $102.50 · 失效位 $100.00" in entry.fields[0].value
    assert "匹配 85/100" in entry.fields[0].value
    assert "W1" not in str(entry.to_dict()) and "US.AMD" not in str(entry.to_dict())
    end = trend_trade_card(priced(), closed=True)
    assert "模拟离场 · AMD 12/18 100C" in end.title
    assert "1 张 · 买一 **$2.50**" in end.description
    assert "+48.00 美元 · +24.00%" in end.description
    assert "10:55:11 ET" in end.description
    assert "10:55 达到持有时限" in end.description
    assert "往返费用 $2" in end.footer.text and "未向券商下单" in end.footer.text
    loss = trend_trade_card(priced(exit=1.75, net=-27, reason="SL"), closed=True)
    assert "失效位" in loss.description and "-27.00 美元 · -13.50%" in loss.description
    assert loss.colour != end.colour


def test_pending_unpriced_and_proxy_never_imply_an_option_exit():
    trade = dict(sample(), reason="TP")
    pending = trend_trade_card(trade, closed=True)
    assert "等待有效买价" in pending.description and "买一 **" not in pending.description
    missed = trend_trade_card(priced(unpriced=True), closed=True)
    assert "未定价" in missed.title and "未计盈亏" in missed.description
    assert "+48.00" not in str(missed.to_dict())
    with pytest.raises(ValueError):
        trend_trade_card({"proxy": True})


def test_trend_close_only_includes_delivered_priced_entries_and_never_shadow():
    trades = [
        priced(),
        priced(exit=1.75, net=-27, reason="SL"),
        priced(exit=2.02, net=0),
        priced(contract="MISSED", missed_entry=True),
        priced(contract="NO_RECEIPT"),
        priced(contract="UNPRICED", unpriced=True),
        priced(contract="PROXY", proxy=True),
        priced(contract="DELETED"),
        priced(contract="NO_BOOK", exit=None),
    ]
    state = dict(
        trades=trades,
        receipts={
            **{f"entry{i}": 100 + i for i in range(len(trades)) if i != 4},
            "entry7": "deleted",
        },
        shadow={"trades": [{"contract": "SHADOW", "net": 999}]},
        observed=386,
        expected=389,
        incomplete=3,
        skipped=2,
        skip_reasons={"报价缺失或失效": 2},
    )
    card = trend_daily_card(DAY, state)
    assert "区间突破动量 · 期权模拟" in card.title
    assert "+21.00 美元" in card.description and "33.3%" in card.description
    assert "已计 3 笔 · 1 胜 1 负 1 平" in card.description
    assert "2026-12-15 ET" in card.description
    assert "10:40–10:55" in card.fields[0].value and "+24.00%" in card.fields[0].value
    assert "386/389" in card.fields[-1].value and "行情不完整 3 分钟" in card.fields[-1].value
    assert "未投递入场 3 笔 · 未定价 2 笔" in card.fields[-1].value
    assert "报价缺失或失效 2" in card.fields[-1].value
    assert "未向券商下单" in card.footer.text
    for omitted in ("SHADOW", "MISSED", "NO_RECEIPT", "UNPRICED", "PROXY", "DELETED", "NO_BOOK"):
        assert omitted not in str(card.to_dict())


def test_zero_sample_has_no_fictitious_net_or_win_rate():
    card = trend_daily_card(DAY, {"trades": [priced()]})
    assert "净盈亏 **—** · 胜率 **—**" in card.description
    assert "已计 0 笔" in card.description and "未投递入场 1 笔" in card.fields[-1].value
    assert "AMD" not in str(card.to_dict())


def test_summary_with_24_option_trades_stays_within_embed_limits():
    card = trend_daily_card(
        DAY,
        dict(
            trades=[priced(contract=f"MSFT 12/18 {i + 100}P") for i in range(24)],
            receipts={f"entry{i}": i + 1 for i in range(24)},
        ),
    )
    assert len(card.fields) <= 25 and len(card) < 6000
    assert all(len(f.value) <= 1024 for f in card.fields)
    assert sum(f.value.count("MSFT") for f in card.fields) == 24
    assert "已计 24 笔" in card.description and "100.0%" in card.description


@pytest.mark.asyncio
async def test_shared_channel_keeps_the_two_strategies_distinct_and_idempotent():
    channel = MagicMock(spec=discord.TextChannel)
    channel.guild = SimpleNamespace(me=SimpleNamespace(id=42))
    new = trend_trade_card(sample())
    old = trade_card(sample())
    assert new.title != old.title
    assert trend_trade_card(priced(), closed=True).title.startswith("区间突破动量 · 模拟离场")
    assert (
        trend_daily_card(DAY, {}).title
        != daily_card(DAY, dict(trades=[], observed=1, expected=389)).title
    )

    async def history(*, limit):
        yield SimpleNamespace(id=1, author=channel.guild.me, embeds=[old])
        yield SimpleNamespace(id=2, author=SimpleNamespace(id=43), embeds=[new])
        yield SimpleNamespace(id=3, author=channel.guild.me, embeds=[new])

    channel.history.side_effect = history
    assert (await deliver(channel, new)).id == 3
    assert (await deliver(channel, old)).id == 1
    channel.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_guild_delivery_cannot_create_edit_or_reconcile_a_direct_message():
    dm = MagicMock(spec=discord.DMChannel)
    card = trend_trade_card(sample())
    with pytest.raises(PermissionError):
        await find_delivery(dm, card)
    with pytest.raises(PermissionError):
        await deliver(dm, card)
    with pytest.raises(PermissionError):
        await deliver(dm, card, existing=123)
    dm.history.assert_not_called()
    dm.send.assert_not_awaited()
    dm.get_partial_message.assert_not_called()
