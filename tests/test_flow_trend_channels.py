"""Offline integration checks for both strategies in the restricted FLOW channels."""

from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
import pytest_asyncio

from app.bot.cogs import flow
from app.config import Settings
from app.db.models import FlowSession, GuildConfig
from app.db.session import Database
from app.integrations.flow_quotes import SYMBOLS, FlowQuotes, OptionQuote, PollQuotes
from app.services.flow_strategy import Bar
from app.services.flow_weighted import ACTIVE, TREND
from app.services.trading_calendar import ET

MINUTE = timedelta(minutes=1)
NOW = datetime(2026, 12, 15, 10, 40, 8, tzinfo=ET)
STAMP = NOW.replace(second=0)
CLOSE = STAMP.replace(hour=16, minute=0)
BOOK = OptionQuote("US.AMD261218C102500", 1.95, 2, NOW, "AMD", date(2026, 12, 18), 102.5, "CALL")
IDS = {"guild_id": 1}
STOCK = "flow_stock_options"
INDEX = "flow_index_options"
RESULTS = "flow_results"


def is_trend(message):
    return message[0] in (STOCK, INDEX, RESULTS) and "区间突破动量" in str(message[1].to_dict())


def series(both=False, symbol="AMD"):
    before = [Bar(STAMP - i * MINUTE, 100, 100.3, 99.7, 100, 1000) for i in range(69, 0, -1)]
    if not both:
        before[0] = replace(before[0], high=102, low=98)
    bars = {s: [*before, Bar(STAMP, 100, 100.3, 99.7, 100, 1000)] for s in SYMBOLS}
    bars[symbol][-1] = Bar(STAMP, 100, 100.8, 99.9, 100.7, 1700)
    return bars


def confirm_breakout(bars):
    # A later close confirms the direction without reaching the underlying target.
    for symbol, rows in bars.items():
        rows.append(
            Bar(STAMP + MINUTE, 100.7, 101.3, 100.6, 101.2, 1600)
            if symbol == "AMD"
            else replace(rows[-1], ts=STAMP + MINUTE)
        )


@pytest.mark.asyncio
async def test_tick_books_share_only_one_poll_and_retry_unavailable_book():
    feed = AsyncMock(spec=FlowQuotes)
    feed.quotes.return_value = {}
    poll = PollQuotes(feed)
    assert await poll.quotes(["US.AMD261218C100000"], NOW) == {}
    assert await poll.select("AMD", "CALL", 100.7, NOW) is None
    feed.select.assert_not_awaited()
    primary = replace(BOOK, code="US.AMD261218C100000", strike=100)
    feed.select.return_value = primary
    retry = NOW.replace(second=16)
    assert await poll.select("AMD", "CALL", 100.7, retry) == primary
    assert await poll.quotes(["US.AMD261218C100000"], retry) == {"US.AMD261218C100000": primary}
    assert feed.select.await_count == feed.quotes.await_count == 1


@pytest_asyncio.fixture
async def desk(monkeypatch):
    db = Database("sqlite+aiosqlite:///:memory:")
    async with db.engine.begin() as conn:
        await conn.run_sync(GuildConfig.__table__.create)
        await conn.run_sync(FlowSession.__table__.create)
    bot = MagicMock()
    bot.get_guild.return_value = SimpleNamespace(id=1, me=SimpleNamespace(id=4))
    bot.wait_until_ready = AsyncMock()
    rooms = {key: MagicMock(spec=discord.TextChannel) for key in flow.ROOMS}
    for key, room in rooms.items():
        room.guild = bot.get_guild.return_value
        room.name = key
    feed = AsyncMock(spec=FlowQuotes)
    feed.select.return_value = BOOK
    feed.bars.return_value = series()
    feed.quotes.return_value = {BOOK.code: BOOK}
    messages = []

    def start(enabled=True, **options):
        return flow.FlowCog(bot, db, IDS, feed, trend_enabled=enabled, **options)

    async def persisted():
        async with db.session() as session:
            return (await session.get(FlowSession, (1, NOW.date()))).payload

    s = SimpleNamespace(
        rooms=rooms,
        bot=bot,
        feed=feed,
        db=db,
        start=start,
        messages=messages,
        read=persisted,
        fail=None,
    )

    async def send(channel, card, *, image, existing, **kwargs):
        assert channel is rooms[channel.name]
        if is_trend((channel.name, card)):
            assert channel.name in (STOCK, INDEX, RESULTS)
            if s.fail and s.fail in card.title:
                raise RuntimeError("channel error")
        mid = existing or len(messages) + 101
        messages.append((channel.name, card, mid, image))
        return SimpleNamespace(id=mid)

    monkeypatch.setattr(flow, "deliver", send)
    monkeypatch.setattr(flow, "private_room", lambda guild, ids, key: rooms[key])
    monkeypatch.setattr(flow, "render_flow_chart", lambda *args: b"chart")
    try:
        yield s
    finally:
        await db.dispose()
        bot.create_dm.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("both", [False, True])
@pytest.mark.parametrize(
    "symbol,room", [("AMD", STOCK), ("SPY", INDEX), ("GLD", INDEX), ("QQQ", INDEX)]
)
async def test_trend_distinct_ledger_retry_close_and_restart(desk, both, symbol, room):
    d = desk
    await d.start().wait()
    d.feed.bars.return_value = series(both, symbol)
    book = (
        BOOK
        if room == STOCK
        else replace(BOOK, symbol=symbol, strike=101, code=f"US.{symbol}261218C101000")
    )
    d.feed.quotes.return_value = {book.code: book}
    await d.start().tick(NOW)
    d.feed.quotes.assert_awaited_once()
    await d.start().tick(NOW)
    payload = await d.read()
    assert len(payload["trades"]) == int(both)
    assert payload["rule"] == ACTIVE.key and payload["trend"]["rule"] == TREND.key
    assert len(payload["trend"]["trades"]) == 1
    assert payload["observed"] == payload["trend"]["observed"] == 1
    assert d.feed.quotes.await_count == 2
    assert sum(c == room for c, *_ in d.messages) == 1
    assert payload["trend"]["delivery"] == "channels"
    assert "owner_id" not in payload["trend"]
    [entry] = [m for m in d.messages if is_trend(m)]
    assert entry[0] == room
    assert entry[3] == b"chart" and "卖一" in entry[1].footer.text
    if both:
        assert payload["receipts"]["entry0"] == entry[2]
        assert "同一信号" in entry[1].fields[0].name
    assert entry[2] == payload["trend"]["receipts"]["entry0"]
    d.feed.quotes.reset_mock()
    d.feed.quotes.return_value = {}
    end = NOW + 15 * MINUTE
    d.feed.bars.return_value = {}
    cog = d.start()
    await cog.tick(end.replace(second=22))
    assert cog.last is None
    pending = [m for m in d.messages if is_trend(m)][-1]
    assert "等待报价" in pending[1].title
    retry = end.replace(second=30)
    d.feed.quotes.return_value = {book.code: replace(book, timestamp=retry, bid=2.50, ask=2.55)}
    await cog.tick(retry)
    assert d.feed.quotes.await_count == 2
    closed = [m for m in d.messages if is_trend(m)][-1]
    assert closed[0] == pending[0] == room
    assert closed[2] == pending[2] and "+25.00%" in closed[1].description
    await cog.tick(CLOSE)
    await d.start().tick(CLOSE + MINUTE)
    payload = await d.read()
    assert payload["finished"] and payload["trend"]["finished"]
    [trend_summary] = [m for m in d.messages if is_trend(m) and "收盘" in m[1].title]
    [w1_summary] = [m for m in d.messages if m[0] == RESULTS and not is_trend(m)]
    assert trend_summary[0] == RESULTS
    assert trend_summary[2] == payload["trend"]["receipts"]["daily"]
    assert "+25.00%" in trend_summary[1].fields[0].value
    assert f"已计 {int(both)} 笔" in w1_summary[1].description
    assert w1_summary[2] == payload["receipts"]["daily"] != trend_summary[2]


@pytest.mark.asyncio
@pytest.mark.parametrize("equity", [None, Decimal("1000")])
async def test_shared_plan_entry_add_tp1_and_stop_are_each_published_once(desk, equity):
    bars = series(both=True)
    desk.feed.bars.return_value = bars
    cog = desk.start(reference_equity_usd=equity)
    expected_ids = {}

    async def poll(now, bid, ask, marker, title):
        desk.feed.quotes.return_value = {BOOK.code: replace(BOOK, timestamp=now, bid=bid, ask=ask)}
        desk.feed.quotes.reset_mock()
        await cog.tick(now)
        # Both strategies must use the same observed book and one shared delivery.
        desk.feed.quotes.assert_awaited_once()
        posts = [m for m in desk.messages if m[0] == STOCK]
        assert len(posts) == len(expected_ids) + 1
        _, card, mid, _ = posts[-1]
        assert title in card.title and "同一信号" in card.fields[0].name
        assert mid not in expected_ids.values()
        expected_ids[marker] = mid
        # Both an ordinary retry and a fresh process must honor the same stored receipts.
        await cog.tick(now)
        await desk.start(reference_equity_usd=equity).tick(now)
        assert [m[2] for m in desk.messages if m[0] == STOCK] == list(expected_ids.values())
        payload = await desk.read()
        for ledger in (payload, payload["trend"]):
            assert len(ledger["trades"]) == 1
            for key, value in expected_ids.items():
                assert ledger["receipts"][key] == value
        [primary] = payload["trades"]
        [trend] = payload["trend"]["trades"]
        assert primary["plan"] == trend["plan"]
        return primary, card

    trade, entry = await poll(NOW, 0.98, 1, "entry0", "入场")
    plan = trade["plan"]
    assert (plan["entry_target"], plan["total_target"]) == (300, 500)
    assert plan["conditional"] is (equity is None)
    assert plan["qty"] == plan["remaining"] == 3 and plan["spent"] == 300
    assert plan["allow_add"] and plan["can_add"] and not plan["added"]
    assert plan["added_qty"] == 0
    assert "首笔目标 $300.00" in entry.description and "计划 3 张" in entry.description
    assert "合计目标 $500.00" in str(entry.to_dict())
    assert ("条件提醒" in str(entry.to_dict())) is (equity is None)

    confirm_breakout(bars)
    later = NOW + MINUTE
    # ceil(($500 - $300) / $110) = 2. The target is not a hard cap.
    trade, add = await poll(later, 1.09, 1.10, "plan0_0", "加仓")
    plan = trade["plan"]
    assert plan["allow_add"] and not plan["can_add"] and plan["added"]
    assert plan["qty"] == 3 and plan["added_qty"] == 2
    assert plan["remaining"] == 5 and plan["basis"] == 1.04 and plan["spent"] == 520
    assert "计划加 2 张" in add.description and "合计 5 张" in add.description
    assert "$520.00" in add.description and "$1.04" in str(add.to_dict())
    assert ("条件提醒" in str(add.to_dict())) is (equity is None)

    trade, tp = await poll(later + timedelta(seconds=8), 1.25, 1.27, "plan0_1", "TP1")
    plan = trade["plan"]
    assert plan["remaining"] == 3 and plan["sl"] == 1.04
    assert "减 2 张" in tp.description and "余 3 张" in tp.description

    trade, close = await poll(later + timedelta(seconds=16), 1.03, 1.05, "exit0", "离场")
    assert trade["reason"] == "PREMIUM_SL" and trade["exit"] == 1.03
    assert "SL" in close.description and "+3.00%" in close.description
    plan = trade["plan"]
    assert plan["remaining"] == 0 and plan["exit_qty"] == 3
    assert [(e["action"], e["qty"]) for e in plan["events"]] == [("ADD", 2), ("TP1", 2)]
    # The final bid is below the new plan basis, but above the original $1 ask.
    await cog.tick(CLOSE)
    await desk.start(reference_equity_usd=equity).tick(CLOSE + MINUTE)
    summaries = [m for m in desk.messages if m[0] == RESULTS]
    assert len(summaries) == 2 and sum(map(is_trend, summaries)) == 1
    for _, card, _, _ in summaries:
        assert "已计 1 笔" in card.description and "+3.00%" in card.fields[0].value


@pytest.mark.asyncio
@pytest.mark.parametrize("equity,added_qty", [("1000", 1), ("570", 0)])
async def test_add_uses_actual_initial_premium_and_respects_equity(desk, equity, added_qty):
    bars = series(both=True)
    desk.feed.bars.return_value = bars
    desk.feed.quotes.return_value = {BOOK.code: replace(BOOK, bid=1.38, ask=1.40)}
    cog = desk.start(reference_equity_usd=Decimal(equity))
    await cog.tick(NOW)
    confirm_breakout(bars)
    # The first three cost $420. One more at $155 covers the $80 gap to $500.
    # At $570 of equity the same $575 total is not allowed.
    later = NOW + MINUTE
    desk.feed.quotes.return_value = {BOOK.code: replace(BOOK, timestamp=later, bid=1.53, ask=1.55)}
    await cog.tick(later)
    payload = await desk.read()
    for ledger in (payload, payload["trend"]):
        [trade] = ledger["trades"]
        plan = trade["plan"]
        assert plan["qty"] == 3 and plan["added_qty"] == added_qty
        assert plan["spent"] == 420 + 155 * added_qty
        assert plan["spent"] <= Decimal(equity)
    assert sum(m[0] == STOCK for m in desk.messages) == 1 + added_qty


@pytest.mark.asyncio
async def test_equity_below_entry_target_blocks_both_strategies(desk):
    desk.feed.bars.return_value = series(both=True)
    desk.feed.quotes.return_value = {BOOK.code: replace(BOOK, bid=0.98, ask=1)}
    for _ in range(2):
        await desk.start(reference_equity_usd=Decimal("299.99")).tick(NOW)
    desk.feed.quotes.assert_not_awaited()
    payload = await desk.read()
    for ledger in (payload, payload["trend"]):
        assert ledger["trades"] == []
        assert "entry0" not in ledger.get("receipts", {})
    assert not [m for m in desk.messages if m[0] in (STOCK, INDEX)]


@pytest.mark.asyncio
async def test_channel_summary_failure_retries_next_day_without_resending_w1(desk):
    d = desk
    d.feed.quotes.return_value = {}
    await d.start().tick(NOW)
    d.fail = "收盘"
    with pytest.raises(RuntimeError, match="Incomplete"):
        await d.start().tick(CLOSE)
    payload = await d.read()
    assert payload["receipts"]["daily"] and not payload["trend"]["receipts"].get("daily")
    d.fail = None
    early = (NOW + timedelta(days=1)).replace(hour=7)
    await d.start().tick(early)
    await d.start().tick(early)
    assert len([m for m in d.messages if m[0] == RESULTS and not is_trend(m)]) == 1
    [report] = [m[1] for m in d.messages if is_trend(m)]
    assert "2026-12-15" in report.description and "已计 0 笔" in report.description
    assert "报价筛除 1 次" in report.fields[-1].value


@pytest.mark.asyncio
@pytest.mark.parametrize("recover", [True, False])
async def test_missed_entry_never_backposts_and_recovers_only_a_real_receipt(desk, recover):
    d = desk
    d.fail = "入场 · "
    with pytest.raises(RuntimeError, match="Incomplete"):
        await d.start().tick(NOW)
    d.fail = None

    async def history(**kwargs):
        if recover:
            trade = (await d.read())["trend"]["trades"][0]
            yield SimpleNamespace(
                id=77, author=d.rooms[STOCK].guild.me, embeds=[flow.trend_trade_card(trade)]
            )

    d.rooms[STOCK].history = history
    await d.start().tick(NOW + MINUTE)
    await d.start().tick(CLOSE)
    payload = (await d.read())["trend"]
    assert (payload["receipts"].get("entry0") == 77) == recover
    cards = [m[1] for m in d.messages if is_trend(m)]
    assert len(cards) == 1 + int(recover)
    assert not any("入场 · " in card.title for card in cards)
    assert f"未投递入场 {int(not recover)} 笔" in cards[-1].fields[-1].value


@pytest.mark.asyncio
async def test_disabled_trend_does_not_backfill(desk):
    await desk.start(False).tick(NOW)
    assert "trend" not in await desk.read()
    await desk.start().tick(CLOSE)
    assert not any(map(is_trend, desk.messages))
    desk.feed.quotes.assert_not_awaited()


@pytest.mark.asyncio
async def test_private_ledger_cannot_be_republished_or_edited_in_a_channel(desk):
    await desk.start(False).tick(NOW)
    legacy = {"owner_id": 3, "trades": [], "receipts": {"entry0": 7}}
    async with desk.db.session() as session:
        row = await session.get(FlowSession, (1, NOW.date()))
        row.payload = {**row.payload, "trend": legacy}
        await session.commit()
    await desk.start().tick(NOW)
    await desk.start().tick(CLOSE)
    await desk.start().tick(CLOSE + MINUTE)
    assert (await desk.read())["trend"] == legacy
    assert not any(map(is_trend, desk.messages))
    assert len([m for m in desk.messages if m[0] == RESULTS]) == 1


@pytest.mark.asyncio
async def test_unsafe_channel_is_blocked_without_rerouting(desk, monkeypatch):
    def restricted(guild, ids, key):
        if key == STOCK:
            raise PermissionError("exposed")
        return desk.rooms[key]

    monkeypatch.setattr(flow, "private_room", restricted)
    with pytest.raises(RuntimeError, match="Incomplete"):
        await desk.start().tick(NOW)
    assert not any(map(is_trend, desk.messages))
    assert not (await desk.read())["trend"]["receipts"]


@pytest.mark.asyncio
async def test_error_in_trend_does_not_roll_back_w1(desk, monkeypatch):
    d = desk
    d.feed.bars.return_value = series(both=True)
    advance = flow.advance

    async def crash(state, *args, **kwargs):
        if kwargs.get("plan") == TREND:
            state["trades"].append({"bad": True})
            raise ValueError("injected")
        await advance(state, *args, **kwargs)

    monkeypatch.setattr(flow, "advance", crash)
    await d.start().tick(NOW)
    payload = await d.read()
    assert payload["receipts"]["entry0"]
    assert payload["trend"]["trades"] == [] and payload["trend"]["errors"] == 1
    assert not [m for m in d.messages if is_trend(m)]


def test_channel_alerts_require_separate_opt_in_and_do_not_unlock_execution(monkeypatch, tmp_path):
    monkeypatch.setenv("DISCORD_GUILD_ID", "1")
    monkeypatch.setenv("FEATURE_FLOW_TREND_OWNER_DM_ENABLED", "true")
    monkeypatch.setenv("FEATURE_FLOW_SIMULATION_ENABLED", "true")
    monkeypatch.setenv("FEATURE_PERSONAL_EXECUTION_ENABLED", "false")
    monkeypatch.delenv("FEATURE_FLOW_TREND_ENABLED", raising=False)
    assert not Settings.load(tmp_path).flow_trend_enabled
    monkeypatch.setenv("FEATURE_FLOW_TREND_ENABLED", "true")
    config = Settings.load(tmp_path)
    assert config.flow_trend_enabled and not config.personal_execution_enabled


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "equity,entry_target,total_target,qty,allow_add",
    [
        ("1000", 300, 500, 0, False),  # Two at $270 would already exceed the total.
        ("2699", 300, 539.8, 0, False),
        ("2700", 300, 540, 2, False),  # The first entry exactly reaches the target.
        ("3000", 300, 600, 2, True),
        ("5000", 500, 1000, 2, True),
        ("6000", 600, 1200, 3, True),  # Round the first entry up, not down.
    ],
)
async def test_strict_equity_handles_integer_contracts_and_preserves_private_limit(
    desk, equity, entry_target, total_target, qty, allow_add
):
    desk.feed.bars.return_value = series(both=True)
    desk.feed.quotes.return_value = {BOOK.code: replace(BOOK, bid=2.69, ask=2.70)}
    await desk.start(reference_equity_usd=Decimal(equity)).tick(NOW)
    payload = await desk.read()
    cards = [m[1] for m in desk.messages if m[0] == STOCK]
    if not qty:
        assert not cards and not payload["trades"] and not payload["trend"]["trades"]
        return
    [card] = cards
    assert "条件提醒" not in str(card.to_dict()) and f"${qty * 270:,.2f}" in card.description
    assert f"${Decimal(equity):,.2f}" not in str(card.to_dict())
    assert "同一信号" in card.fields[0].name
    assert len([m[1] for m in desk.messages if m[0] == flow.TRACKER][-1].fields) == 1
    for record in (payload, payload["trend"]):
        [trade] = record["trades"]
        plan = trade["plan"]
        assert not plan["conditional"]
        assert (plan["entry_target"], plan["total_target"]) == (entry_target, total_target)
        assert plan["qty"] == qty and plan["spent"] == qty * 270
        assert plan["can_add"] is plan["allow_add"] is allow_add
