"""Opening board, private delivery and live/shadow separation. No broker or Discord."""

import json
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from app.bot.cogs import flow
from app.bot.flow_delivery import daily_card, deliver
from app.bot.flow_opening import opening_card
from app.db.models import FlowSession, GuildConfig
from app.db.session import Database
from app.integrations.flow_quotes import FlowQuotes, OptionQuote
from app.services.flow_opening import opening_snapshot
from app.services.flow_opening_rules import ETFS, entry_context, update_board
from app.services.flow_strategy import Bar
from app.services.trading_calendar import ET

OPEN = datetime(2026, 12, 15, 9, 30, tzinfo=ET)
MIN = timedelta(minutes=1)


def series(n):
    return [Bar(OPEN + i * MIN, 100, 100.3, 99.7, 100, 1000) for i in range(1, n + 1)]


def data(n):
    s = opening_snapshot(series(n), [], OPEN + n * MIN)
    return dict.fromkeys(ETFS, s)


@pytest.mark.asyncio
async def test_durable_single_board_including_updated_charts_and_transitions(monkeypatch):
    feed = SimpleNamespace(prior_bars={})
    state = {"receipts": {}}
    guild = SimpleNamespace(id=1)
    calls = []

    async def send(room, card, **options):
        assert room.id == 17
        calls.append((options.get("existing"), card, options.get("image")))
        return SimpleNamespace(id=options.get("existing") or 99)

    monkeypatch.setattr(flow, "deliver", send)
    monkeypatch.setattr(
        flow,
        "private_room",
        lambda g, ids, room: SimpleNamespace(id=17 if room == "flow_market" else 0),
    )
    rising = series(30)
    for i in range(31, 41):
        start = 100 + (i - 31) * 0.2
        rising.append(Bar(OPEN + i * MIN, start, start + 0.25, start - 0.01, start + 0.2, 500))
    for n in (4, 5, 5, 8, 10, 15, 19, 20, 25, 30, 35, 40, 40):
        now = OPEN + n * MIN
        # Simulate a process restart and serialized JSONB state on every tick.
        cog = flow.FlowCog(None, None, {}, feed, opening_enabled=True)
        state = json.loads(json.dumps(state))
        cog._opening_context({"SPY": rising[:n], "QQQ": series(n), "GLD": series(n)}, now)
        await cog._opening_board(state, guild, now)
    # The 10:05 first leg edits the same card. Only the confirmed 10:10 pair notifies.
    assert [c[0] for c in calls] == [None, 99, 99, 99, 99, None]
    stamps = ("09:35", "09:45", "10:00", "10:05", "10:10")
    for call, stamp in zip(calls[:-1], stamps, strict=True):
        assert stamp in call[1].description
    assert "下一根收阳" in calls[3][1].fields[0].value
    assert "已确认" in calls[4][1].fields[0].value
    assert len({png for _, _, png in calls if png}) == 5
    assert calls[-1][1].url.endswith("/1/17/99")
    assert "结构变化" in calls[-1][1].title
    assert state["receipts"]["opening"] == 99
    assert state["opening_board"]["alerts"]["SPY"] == [(OPEN + 40 * MIN).isoformat()]


def test_cooldown_alert_cap_and_no_delayed_or_overnight_transition():
    book = {}
    notices = []
    for n in range(30, 121, 5):
        now = OPEN + n * MIN
        snap = data(n)["SPY"]
        if n % 10:
            snap.update(regime="continuation", side=1)
        version, changes = update_board(book, now, {"SPY": snap})
        if changes:
            book["alerts"]["SPY"].append(snap["asof"])
            notices.append(n)
        assert version
    assert notices == [35, 55]
    assert update_board(book, OPEN + 125 * MIN, data(125)) == (None, [])
    old = {}
    update_board(old, OPEN + 30 * MIN, data(30))
    moved = data(40)["SPY"] | {"regime": "continuation", "side": 1}
    assert not update_board(old, OPEN + 40 * MIN, {"SPY": moved})[1]


def test_candidate_uses_only_most_recent_five_minute_cut_and_stock_context_is_not_filter():
    snap = data(20)
    at = OPEN + 21 * MIN
    assert entry_context("SPY", "PUT", at, snap)["relation"] == "neutral"
    assert "大盘参考" in entry_context("TSLA", "CALL", at, snap)["headline"]
    assert entry_context("SPY", "PUT", at, data(25)) is None
    assert entry_context("SPY", "PUT", at, data(15)) is None
    assert entry_context("SPY", "PUT", OPEN + 121 * MIN, data(120)) is None


@pytest.mark.asyncio
async def test_missing_receipt_reuses_today_board_and_replaces_attachment():
    original = opening_card(data(5))
    channel = MagicMock(spec=discord.TextChannel)
    channel.guild.me.id = 31

    async def history(limit):
        assert limit == 40
        for i, card in enumerate([opening_card(data(5), replay=True), original]):
            yield SimpleNamespace(author=channel.guild.me, embeds=[card], id=40 + i)

    channel.history = history
    msg = channel.get_partial_message.return_value
    msg.edit = AsyncMock(return_value=SimpleNamespace(id=41))
    new = opening_card(data(30))
    edited = await deliver(channel, new, image=b"new png")
    assert edited.id == 41
    channel.get_partial_message.assert_called_once_with(41)
    assert msg.edit.await_args.kwargs["attachments"][0].filename == "opening.png"
    assert new.image.url == "attachment://opening.png"
    channel.send.assert_not_called()


@pytest.mark.asyncio
async def test_only_trend_enters_room_while_first_keeps_shadow_quotes(monkeypatch):
    db = Database("sqlite+aiosqlite:///:memory:")
    async with db.engine.begin() as conn:
        await conn.run_sync(GuildConfig.__table__.create)
        await conn.run_sync(FlowSession.__table__.create)
    ts = OPEN + 70 * MIN
    now = ts.replace(second=8)
    series1 = series(69) + [Bar(ts, 100, 100.8, 99.9, 100.7, 1700)]
    bars = {"SPY": series1}
    feed = FlowQuotes("localhost", 11111, sdk=True)
    expiry = date(2026, 12, 18)
    feed.expirations = AsyncMock(return_value=(expiry,))
    book = OptionQuote("US.SPY261218C101000", 1.95, 2, now, "SPY", expiry, 101, "CALL")
    feed.quotes = AsyncMock(return_value={book.code: book})
    bot = MagicMock()
    bot.get_guild.return_value = SimpleNamespace(id=1)
    cog = flow.FlowCog(bot, db, dict(guild_id=1), feed, trend_enabled=True, opening_enabled=True)
    sent = []

    async def publish(channel, card, **kw):
        sent.append(card)
        return SimpleNamespace(id=15)

    monkeypatch.setattr(flow, "private_room", lambda guild, ids, key: key)
    monkeypatch.setattr(flow, "deliver", publish)
    try:
        state = {}
        await cog._advance_plans(state, bars, now, OPEN.replace(hour=16, minute=0))
        assert feed.quotes.await_count == 1
        assert state["trades"][0]["opening_shadow"]
        assert not state["trend"]["trades"][0].get("opening_shadow")
        async with db.session() as session:
            session.add(FlowSession(guild_id=1, session_date=now.date(), payload=state))
            await session.commit()
        await cog.publish(now.date(), bars, now, dashboard=False)
        await cog.publish(now.date(), bars, now, dashboard=False)
        assert len(sent) == 1 and sent[0].fields[0].name == "区间突破动量"
        assert "开盘结构 · 10:40" in sent[0].fields[0].value
        async with db.session() as session:
            result = (await session.get(FlowSession, (1, now.date()))).payload
            assert "entry0" not in result["receipts"]
            assert result["trend"]["receipts"]["entry0"] == 15
            card = daily_card(now.date(), result)
            assert "未投递入场 0 笔" in str(card.to_dict())
    finally:
        await db.dispose()


def test_next_bar_condition_is_replaced_when_it_expires_without_new_alert():
    book = {}
    for minute, leg in [(5, 0), (10, 1), (15, 0), (20, -1), (25, 0)]:
        now = OPEN + minute * MIN
        snap = data(minute)["SPY"] | {"first_leg": leg}
        version, notices = update_board(book, now, {"SPY": snap})
        assert version and not notices
        assert update_board(book, now, {"SPY": snap}) == (None, [])
