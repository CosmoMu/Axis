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
    plan_card,
    tracking_card,
    trade_card,
    trend_daily_card,
    trend_trade_card,
)
from app.services.flow import signal_data
from app.services.flow_plan import premium_targets, start_plan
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


@pytest.mark.parametrize("render", [trade_card, trend_trade_card])
def test_real_notice_is_compact_and_excludes_simulation(render):
    entry = render(sample())
    assert entry.title == "入场 · AMD 12/18 100C"
    assert entry.description.startswith("**$2.00**")
    assert "看涨" in entry.description and "10:40" in entry.description
    assert "匹配" not in entry.description and "匹配 85/100" in entry.fields[0].value
    assert "卖一" in entry.footer.text and "15 分钟" in entry.footer.text
    end = render(priced(), closed=True)
    assert end.title == "离场 · AMD 12/18 100C"
    assert "$2.00 → $2.50" in end.description and "+25.00%" in end.description
    assert "买一" in end.footer.text and "达到跟踪时限" in end.description
    for card in (entry, end):
        assert not any(
            x in str(card.to_dict()) for x in ("模拟", "手续费", "净盈亏", "成交", "US.AMD")
        )
    loss = render(priced(exit=1.75, net=-27, reason="SL"), closed=True)
    assert "失效位" in loss.description and "-12.50%" in loss.description
    assert loss.colour != end.colour


@pytest.mark.parametrize("render", [trade_card, trend_trade_card])
def test_risk20_notice_is_stable_while_tracker_shows_current_sl(render):
    plan = start_plan(1.0, targets=premium_targets(), policy="risk20")
    trade = dict(sample(), entry=1.0, plan=plan, comparisons={"base25": {"sl": 0.75}})
    state = dict(trades=[trade], receipts={"entry0": 123})
    original = render(trade, shared=True)
    assert "初始 SL $0.80（−20%）" in original.description
    summary = original.fields[0].value
    assert "失效 $100.00（触及即提醒离场）" in summary
    assert "浮盈达 10%" in summary and "最高买一 × 85%，只升不降" in summary
    assert "顺势加仓一次 · 合计目标 $500.00" in summary
    assert "追加权利金不超过首笔" in summary and "新均价的 90%" in summary
    initial = tracking_card(DAY, state, {}, STAMP, {})
    assert "SL $0.80" in initial.fields[0].value and "移动 SL" not in initial.fields[0].value

    plan.update(can_add=False, spent=520, basis=1.04, remaining=3, sl=1.19, trail_active=True)
    assert render(trade, shared=True).to_dict() == original.to_dict()
    current = tracking_card(DAY, state, {}, STAMP, {})
    assert "移动 SL $1.19" in current.fields[0].value
    for card in (original, current):
        assert all(x not in str(card.to_dict()) for x in ("risk20", "base25", "$0.75"))


def test_risk20_no_add_and_tp1_do_not_promise_a_lower_stop():
    plan = start_plan(2.50, targets=premium_targets(), policy="risk20")
    trade = dict(sample(), entry=2.50, plan=plan)
    summary = trade_card(trade).fields[0].value
    assert "仅首笔 · 不加仓" in summary and "合计目标" not in summary
    event = dict(
        action="TP1",
        qty=1,
        remaining=1,
        price=3.20,
        basis=2.50,
        sl=2.72,
        at=(STAMP + timedelta(minutes=2)).isoformat(),
    )
    tp = plan_card(trade, event, trend=True, shared=False)
    assert "SL → $2.72" in tp.description and "SL 不低于参考均价" in tp.fields[0].value
    legacy = plan_card(sample(), event, trend=True, shared=False)
    assert "SL 上移至参考均价" in legacy.fields[0].value


@pytest.mark.parametrize("render", [trade_card, trend_trade_card])
def test_conditionally_sized_entry_and_add_are_stable_when_the_plan_changes(render):
    plan = dict(
        entry_target=300,
        total_target=500,
        conditional=True,
        qty=3,
        remaining=3,
        allow_add=True,
        can_add=True,
        spent=300,
        sl=0.80,
        basis=1.00,
    )
    note = "价差 2.0% · Delta 0.48"
    trade = dict(sample(), entry=1.00, plan=plan, selection_note=note)
    original = render(trade, shared=True)
    assert "首笔目标 $300.00" in original.description
    assert "计划 3 张 · 权利金 $300.00" in original.description
    assert "条件提醒" in original.description and "SL $0.80" in original.description
    assert "合计目标 $500.00" in original.fields[0].value
    assert original.fields[0].value.endswith(f"选约 · {note}")

    event = dict(
        action="ADD",
        qty=2,
        remaining=5,
        price=1.10,
        basis=1.04,
        sl=0.936,
        at=(STAMP + timedelta(minutes=1)).isoformat(),
    )
    plan.update(remaining=5, can_add=False, spent=520, sl=0.936, basis=1.04, events=[event])
    add = plan_card(trade, event, trend=False, shared=True)
    assert "计划加 2 张" in add.description and "$1.10" in add.description
    assert "计划合计 5 张 · 权利金 $520.00" in add.description
    assert "合计目标 $500.00" in add.description and "SL → $0.94" in add.description
    assert "参考均价 $1.04" in add.fields[0].value
    assert "TP1 $1.25 · TP2 $1.46" in add.fields[0].value
    assert "条件提醒" in add.fields[0].value and note not in str(add.to_dict())

    plan.update(remaining=3, sl=1.04)
    assert render(trade, shared=True).to_dict() == original.to_dict()
    assert plan_card(trade, event, trend=False, shared=True).to_dict() == add.to_dict()
    close = render(priced(entry=1, plan=plan, selection_note=note), closed=True)
    assert note not in str(close.to_dict())
    for card in (original, add, close):
        assert all(
            word not in str(card.to_dict())
            for word in (
                "账户需",
                "本金",
                "权益",
                "20%",
                "加 1 张",
                "成交",
                "模拟",
            )
        )


def test_custom_targets_and_rounded_contract_premiums_are_distinct():
    plan = dict(
        entry_target=500,
        total_target=1000,
        conditional=False,
        qty=4,
        allow_add=True,
        can_add=False,
        reference_equity_usd=5000,
        spent=1140,
    )
    trade = dict(sample(), entry=1.35, plan=plan)
    entry = trade_card(trade)
    assert "首笔目标 $500.00" in entry.description and "权利金 $540.00" in entry.description
    assert "合计目标 $1,000.00" in entry.fields[0].value and "选约" not in entry.fields[0].value
    event = dict(
        action="ADD",
        price=1.50,
        qty=4,
        remaining=8,
        basis=1.425,
        sl=1.2825,
        at=(STAMP + timedelta(minutes=1)).isoformat(),
    )
    add = plan_card(trade, event, trend=True, shared=False)
    assert "计划加 4 张" in add.description and "计划合计 8 张" in add.description
    assert "权利金 $1,140.00" in add.description and "合计目标 $1,000.00" in add.description
    for card in (entry, add):
        assert all(
            word not in str(card.to_dict()) for word in ("条件提醒", "5,000", "5000", "本金")
        )


def test_single_entry_and_legacy_plans_never_advertise_unavailable_adds_or_new_targets():
    plan = dict(entry_target=300, total_target=500, qty=1, allow_add=False)
    first = trend_trade_card(dict(sample(), entry=5, plan=plan))
    assert "仅首笔" in first.fields[0].value and "合计目标" not in first.fields[0].value
    old = dict(sample(), plan=dict(qty=3, budget=None, minimum=500, spent=820))
    event = dict(
        action="ADD",
        price=2.2,
        qty=1,
        remaining=4,
        basis=2.05,
        sl=1.845,
        at=(STAMP + timedelta(minutes=1)).isoformat(),
    )
    entry = trade_card(old)
    add = plan_card(old, event, trend=False, shared=False)
    assert "计划 3 张" in entry.description and "$600.00" in entry.description
    assert "计划合计 4 张" in add.description and "$820.00" in add.description
    for card in (entry, add):
        assert all(
            word not in str(card.to_dict())
            for word in (
                "首笔目标",
                "合计目标",
                "条件提醒",
                "本金",
                "账户需",
                "20%",
            )
        )


def test_pending_unpriced_and_proxy_never_imply_an_option_exit():
    trade = dict(sample(), reason="TP")
    pending = trend_trade_card(trade, closed=True)
    assert "等待有效买价" in pending.description and "买一 **" not in pending.description
    missed = trend_trade_card(priced(unpriced=True), closed=True)
    assert "缺报价" in missed.title and "不计涨跌" in missed.description
    assert "+48.00" not in str(missed.to_dict())
    with pytest.raises(ValueError):
        trend_trade_card({"proxy": True})


def test_trend_close_only_includes_delivered_priced_entries_and_never_shadow():
    trades = [
        priced(),
        priced(exit=1.75, reason="SL"),
        priced(exit=2.00),
        priced(contract="MISSED", missed_entry=True),
        priced(contract="NO_RECEIPT"),
        priced(contract="UNPRICED", unpriced=True),
        priced(contract="PROXY", proxy=True),
        priced(contract="DELETED"),
        priced(contract="NO_BOOK", exit=None),
        priced(contract="NO_STAMP", exit_at=None),
        priced(contract="BAD_ASK", entry=0),
        priced(contract="BAD_BID", exit=-1),
        priced(contract="BAD_TIME", exit_at="not-a-time"),
        priced(contract="TOO_EARLY", exit_at=STAMP.isoformat()),
        priced(contract="WRONG_DAY", exit_at=(STAMP + timedelta(days=1)).isoformat()),
    ]
    # Historic accounting fields must not alter the quoted change.
    trades[0].pop("net", None)
    trades[1]["net"] = 999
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
    assert card.title == "区间突破动量 · 收盘"
    assert "上涨比例 **33.3%** · 已计 3 笔" in card.description
    assert "上涨 1 笔 · 下跌 1 笔 · 持平 1 笔" in card.description
    assert "2026-12-15 ET · 首次卖一 → 离场买一" in card.description
    rows = card.fields[0].value
    assert "10:40–10:55" in rows and "$2.00 → $2.50 · +25.00%" in rows
    assert "$2.00 → $1.75 · -12.50%" in rows and "$2.00 → $2.00 · 0.00%" in rows
    assert "386/389" in card.fields[-1].value and "行情不完整 3 分钟" in card.fields[-1].value
    assert "未投递入场 3 笔 · 未定价 8 笔" in card.fields[-1].value
    assert "报价缺失或失效 2" in card.fields[-1].value
    assert "未向券商下单" in card.footer.text
    text = str(card.to_dict())
    assert all(trade["contract"] not in text for trade in trades[3:])
    assert all(term not in text for term in ("SHADOW", "999", "模拟", "盈亏", "费用", "胜率", "张"))


def test_zero_sample_has_no_fictitious_rise_rate():
    card = trend_daily_card(DAY, {"trades": [priced()]})
    assert "上涨比例 **—** · 已计 0 笔" in card.description
    assert "未投递入场 1 笔" in card.fields[-1].value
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
    assert new.title == old.title and new.fields[0].name != old.fields[0].name
    assert trend_trade_card(priced(), closed=True).title.startswith("离场 · ")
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
