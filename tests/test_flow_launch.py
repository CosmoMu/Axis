"""W1 forward launch. No Discord, OpenD or production DB traffic."""

from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.bot.blueprint import load_blueprint
from app.bot.cogs import flow
from app.bot.flow_delivery import ROOMS, TRACKER, daily_card, tracking_card
from app.db.models import FlowSession, GuildConfig
from app.db.session import Database
from app.services.flow import signal_data
from app.services.flow_strategy import Bar, Signal
from app.services.flow_universe import ACTIVE_SYMBOLS, session_symbols
from app.services.trading_calendar import ET

NOW = datetime(2026, 12, 14, 10, 30, 8, tzinfo=ET)
STAMP = NOW.replace(second=0)
MINUTE = timedelta(minutes=1)
IDS = {"guild_id": 1, "channels": {k: i for i, k in enumerate(ROOMS, 100)}}


def sample():
    signal = Signal("first", STAMP, "CALL", 100, 99, 101.5, 15, "W1")
    return dict(
        symbol="AMD",
        signal=signal_data(signal),
        entry=2.2,
        entry_at=NOW.isoformat(),
        code="US.AMD261218C100000",
        contract="AMD 12/18 100C",
    )


def test_names_and_topics_match_blueprints():
    root = Path(__file__).resolve().parents[1]
    current = root / "config/discord_blueprint.yaml"
    assert (
        current.read_bytes() == (root / "docs/config-reference/discord_blueprint.yaml").read_bytes()
    )
    channels = [
        ch
        for group in load_blueprint(current).categories
        for ch in group.channels
        if ch.key.startswith("flow_")
    ]
    assert {ch.key: ch.name for ch in channels} == ROOMS
    assert all(ch.topic and "SPXW" not in ch.topic for ch in channels)
    assert ROOMS[TRACKER] == "⚡・交易信号"


def test_tracker_uses_current_underlying_only_and_links_entry():
    trade = sample()
    state = dict(trades=[trade, dict(sample(), missed_entry=True)], receipts={"entry0": 321})
    bars = {"AMD": [Bar(STAMP, 100, 101, 99, 100.2, 50)]}
    state["shadow"] = {"trades": [dict(symbol="PRIVATE", net=999)]}
    card = tracking_card(NOW.date(), state, bars, NOW, IDS)
    [field] = card.fields
    assert "剩余 15 分钟" in field.name and "标的 $100.20" in field.value
    assert f"/1/{IDS['channels']['flow_futures']}/321" in field.value
    trade["entry_channel_id"] = 8888
    original = tracking_card(NOW.date(), state, bars, NOW, IDS)
    assert "/1/8888/321" in original.fields[0].value
    assert "PRIVATE" not in str(card.to_dict())
    assert "行情 1/12" in card.description and "GLD" not in card.description
    stale = tracking_card(NOW.date(), state, bars, NOW + MINUTE, IDS)
    assert "标的 —" in stale.fields[0].value and "$100.20" not in stale.fields[0].value
    trade["reason"] = "TIME"
    assert "等待离场报价" in tracking_card(NOW.date(), state, {}, NOW, IDS).fields[0].name
    trade["unpriced"] = True
    state["finished"] = True
    end = tracking_card(NOW.date(), state, {}, NOW + timedelta(days=1), IDS)
    assert not end.fields and "已结束 **1**" in end.description and "2026-12-14" in end.description


def test_tracker_uses_each_strategy_receipt_for_the_same_contract():
    trend = dict(
        delivery="channels",
        trades=[sample(), dict(sample(), unpriced=True)],
        receipts={"entry0": 222, "entry1": 333},
    )
    state = dict(trades=[sample()], receipts={"entry0": 111}, trend=trend)
    card = tracking_card(NOW.date(), state, {}, NOW, IDS)
    assert "**开盘首破**　跟踪中 **1**　已结束 **0**" in card.description
    assert "**区间突破动量**　跟踪中 **1**　已结束 **1**" in card.description
    first, momentum = card.fields
    assert "开盘首破 · AMD 12/18 100C" in first.name and "/111)" in first.value
    assert "区间突破动量 · AMD 12/18 100C" in momentum.name and "/222)" in momentum.value
    state["trades"][0]["exit_at"] = NOW.isoformat()
    trend["trades"][0]["exit_at"] = NOW.isoformat()
    state["finished"] = True
    end = tracking_card(NOW.date(), state, {}, NOW, IDS)
    assert not end.fields
    assert "**开盘首破**　跟踪中 **0**　已结束 **1**" in end.description
    assert "**区间突破动量**　跟踪中 **0**　已结束 **2**" in end.description


def test_tracker_counts_dynamic_coverage_and_preserves_all_open_signals():
    ranked = tuple(f"HOT{letter}" for letter in "ABCDEFGHIJKLMNO")
    symbols = ACTIVE_SYMBOLS + ranked
    trades = [dict(sample(), symbol=s, contract=f"{s} 12/18 100C") for s in symbols]
    state = dict(trades=trades, receipts={f"entry{i}": i + 1 for i in range(len(trades))})
    trend = dict(state, delivery="channels", receipts={f"entry{i}": i + 100 for i in range(27)})
    bars = dict.fromkeys(symbols, [Bar(STAMP, 100, 101, 99, 100.2, 50)])
    bars["HOTO"] = [Bar(STAMP - MINUTE, 100, 101, 99, 100.2, 50)]
    with session_symbols(ranked):
        card = tracking_card(NOW.date(), dict(state, trend=trend), bars, NOW, IDS)
    assert "行情 26/27" in card.description and "分钟线缺失 · HOTO" in card.description
    assert len(card.fields) <= 25 and len(card) < 6000
    assert all(len(field.value) <= 1024 for field in card.fields)
    for name in ("开盘首破", "区间突破动量"):
        lines = [line for f in card.fields if f.name == name for line in f.value.splitlines()]
        assert [line.split()[0] for line in lines] == list(symbols)
        assert "标的 —" in lines[-1]


@pytest.mark.parametrize(
    "metadata", [{}, {"delivery": "dm"}, {"delivery": "channels", "owner_id": 5}]
)
def test_tracker_never_replays_private_or_unmarked_trend_entries(metadata):
    state = dict(
        trades=[],
        trend=dict(**metadata, receipts={"entry0": 333}, trades=[sample()]),
    )
    card = tracking_card(NOW.date(), state, {}, NOW, IDS)
    assert not card.fields and "区间突破动量" not in card.description


def test_tracker_excludes_undelivered_and_shadow_entries_from_both_totals():
    book = dict(
        trades=[sample() for _ in range(6)],
        receipts={"entry0": "deleted", "entry1": 0, "entry2": -1, "entry3": True, "entry4": 555},
    )
    book["trades"][4].update(missed_entry=True, exit_at=NOW.isoformat())
    state = dict(**book, trend=dict(**book, delivery="channels"), shadow={"trades": [sample()]})
    card = tracking_card(NOW.date(), state, {}, NOW, IDS)
    assert not card.fields
    assert card.description.count("跟踪中 **0**　已结束 **0**") == 2


def test_daily_never_reports_unseen_entry_or_shadow_profit():
    trade = dict(sample(), reason="TP", exit=2.80, exit_at=(NOW + MINUTE).isoformat())
    shadow = dict(trades=[{"symbol": "PRIVATE", "net": 999}])
    state = dict(
        trades=[trade, trade, trade, trade, trade, dict(trade, missed_entry=True)],
        receipts={"entry1": 0, "entry2": -1, "entry3": True, "entry4": "deleted", "entry5": 333},
        shadow=shadow,
        trend={"trades": [trade], "receipts": {"entry0": 444}},
        observed=300,
        expected=389,
        skip_reasons={"报价缺失或失效": 2},
        skipped=2,
    )
    card = daily_card(NOW.date(), state)
    assert "未投递入场 6 笔" in card.fields[-1].value
    assert "报价缺失或失效 2" in card.fields[-1].value
    assert "上涨比例 **—** · 已计 0 笔" in card.description
    assert all(term not in str(card.to_dict()) for term in ("AMD", "PRIVATE", "999"))


@pytest.mark.asyncio
async def test_expired_entry_never_sends_an_orphan_exit(monkeypatch):
    db = Database("sqlite+aiosqlite:///:memory:")
    try:
        async with db.engine.begin() as conn:
            await conn.run_sync(GuildConfig.__table__.create)
            await conn.run_sync(FlowSession.__table__.create)
        state = {
            "trades": [dict(sample(), reason="TP", net=8, exit_at=(NOW + MINUTE).isoformat())],
            "observed": 2,
            "expected": 389,
        }
        async with db.session() as session:
            session.add(FlowSession(guild_id=1, session_date=NOW.date(), payload=state))
            await session.commit()
        bot = MagicMock()
        bot.get_guild.return_value = SimpleNamespace(id=1)
        monkeypatch.setattr(flow, "private_room", lambda g, ids, key: key)
        send = AsyncMock(return_value=SimpleNamespace(id=1234))
        monkeypatch.setattr(flow, "deliver", send)
        cog = flow.FlowCog(bot, db, IDS, AsyncMock())
        await cog.publish(NOW.date(), {}, NOW + MINUTE, dashboard=False)
        send.assert_not_awaited()
        await cog.settle(NOW.date())
        send.assert_awaited_once()
        assert send.await_args.args[0] == "flow_futures"
        assert "未投递入场 1 笔" in send.await_args.args[1].fields[-1].value
        await cog.settle(NOW.date())
        send.assert_awaited_once()
    finally:
        await db.dispose()
