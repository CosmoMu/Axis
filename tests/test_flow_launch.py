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
    assert "追踪" in ROOMS[TRACKER]


def test_tracker_uses_current_underlying_only_and_links_entry():
    trade = sample()
    state = dict(trades=[trade, dict(sample(), missed_entry=True)], receipts={"entry0": 321})
    bars = {"AMD": [Bar(STAMP, 100, 101, 99, 100.2, 50)]}
    state["shadow"] = {"trades": [dict(symbol="PRIVATE", net=999)]}
    card = tracking_card(NOW.date(), state, bars, NOW, IDS)
    [field] = card.fields
    assert "剩余 15 分钟" in field.name and "标的 $100.20" in field.value
    assert f"/1/{IDS['channels']['flow_stock_options']}/321" in field.value
    assert "PRIVATE" not in str(card.to_dict())
    assert "行情 1/8" in card.description
    stale = tracking_card(NOW.date(), state, bars, NOW + MINUTE, IDS)
    assert "标的 —" in stale.fields[0].value and "$100.20" not in stale.fields[0].value
    trade["reason"] = "TIME"
    assert "等待离场报价" in tracking_card(NOW.date(), state, {}, NOW, IDS).fields[0].name
    trade["unpriced"] = True
    state["finished"] = True
    end = tracking_card(NOW.date(), state, {}, NOW + timedelta(days=1), IDS)
    assert not end.fields and "已结束 **1**" in end.description and "2026-12-14" in end.description


def test_daily_never_reports_unseen_entry_or_shadow_profit():
    skipped = dict(sample(), missed_entry=True, reason="TP", net=999.5)
    shadow = dict(trades=[{"symbol": "PRIVATE", "net": 999}])
    state = dict(
        trades=[skipped],
        shadow=shadow,
        observed=300,
        expected=389,
        skip_reasons={"报价缺失或失效": 2},
        skipped=2,
    )
    card = daily_card(NOW.date(), state)
    assert "未投递入场 1 次" in card.description
    assert "报价缺失或失效 2" in card.description
    assert "净额 **—**" in card.description and not card.fields
    assert "999" not in str(card.to_dict())


@pytest.mark.asyncio
async def test_challenger_failure_does_not_change_primary(monkeypatch):
    def broken(snapshot, *args):
        snapshot["shadow"]["trades"].append("discard me")
        raise RuntimeError("silent test")

    monkeypatch.setattr(flow, "observe", broken)
    state = {"trades": [sample()], "shadow": {"trades": []}}
    await flow.FlowCog.compare(state, {}, NOW, STAMP)
    assert state == {"trades": [sample()], "shadow": {"trades": []}, "shadow_errors": 1}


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
        assert send.await_args.args[0] == "flow_results"
        assert "未投递入场 1 次" in send.await_args.args[1].description
        await cog.settle(NOW.date())
        send.assert_awaited_once()
    finally:
        await db.dispose()
