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
from app.services.flow import advance, finish, needs_quotes, signal_data
from app.services.flow_plan import CONTROLS, PRIMARY, premium_targets, start_plan
from app.services.flow_strategy import Bar, Signal
from app.services.flow_weighted import ACTIVE, TREND
from app.services.trading_calendar import ET

MINUTE = timedelta(minutes=1)
NOW = datetime(2026, 12, 15, 10, 40, 8, tzinfo=ET)
STAMP = NOW.replace(second=0)
CLOSE = STAMP.replace(hour=16, minute=0)
BOOK = OptionQuote("US.AMD261218C102500", 1.95, 2, NOW, "AMD", date(2026, 12, 18), 102.5, "CALL")
IDS = {"guild_id": 1}


def is_summary(message):
    return message[0] == flow.TRACKER and message[1].title.endswith(" · 收盘")


def is_action(message):
    return (
        message[0] == flow.TRACKER
        and message[1].title != "AXIS · 交易信号"
        and not is_summary(message)
    )


def is_trend(message):
    return (is_action(message) or is_summary(message)) and "区间突破动量" in str(
        message[1].to_dict()
    )


def series(both=False, symbol="AMD"):
    before = [Bar(STAMP - i * MINUTE, 100, 100.3, 99.7, 100, 1000) for i in range(69, 0, -1)]
    if not both:
        before[0] = replace(before[0], high=102, low=98)
    bars = {s: [*before, Bar(STAMP, 100, 100.3, 99.7, 100, 1000)] for s in SYMBOLS}
    # Align the preceding hour for an 85-point direct entry on the trigger bar.
    bars[symbol][-61] = replace(bars[symbol][-61], open=99.99)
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
async def test_insufficient_volume_is_rejected_before_reading_option_quotes(desk):
    bars = series(both=True)
    desk.feed.bars.return_value = bars
    bars["AMD"][-1] = replace(bars["AMD"][-1], volume=1249)
    await desk.start().tick(NOW)
    desk.feed.quotes.assert_not_awaited()
    for ledger in [(await desk.read()), (await desk.read())["trend"]]:
        assert not ledger["trades"]
        assert any("1.25" in reason for reason in ledger["skip_reasons"])


@pytest.mark.asyncio
async def test_new_volume_boundary_stop_and_prior_policy_are_independent(desk):
    bars = series(both=True)
    bars["AMD"][-1] = replace(bars["AMD"][-1], volume=1250)
    desk.feed.bars.return_value = bars
    await desk.start().tick(NOW)
    [card] = [m[1] for m in desk.messages if is_action(m)]
    assert "初始 SL $1.40（−30%）" in card.description
    assert "突破量 1.25 倍" in card.fields[0].value
    for seconds, bid in ((8, 1.55), (16, 1.4)):
        now = NOW + timedelta(seconds=seconds)
        desk.feed.quotes.return_value = {
            BOOK.code: replace(BOOK, timestamp=now, bid=bid, ask=bid + 0.01)
        }
        await desk.start().tick(now)
        [trade] = (await desk.read())["trades"]
        assert trade["plan"]["policy"] == "risk30"
        assert trade["comparisons"]["risk20"]["exit"] == 1.55
        if seconds == 8:
            assert "reason" not in trade
        else:
            assert trade["reason"] == "PREMIUM_SL" and trade["exit"] == 1.4
    assert len([m for m in desk.messages if is_action(m)]) == 2


@pytest.mark.asyncio
async def test_control_exits_survive_restart_without_extra_posts_or_duplicate_book_reads(desk):
    bars = series(both=True)
    desk.feed.bars.return_value = bars
    cog = desk.start(reference_equity_usd=Decimal("1000"))

    async def poll(seconds, bid, ask):
        now = NOW + timedelta(seconds=seconds)
        desk.feed.quotes.return_value = {BOOK.code: replace(BOOK, timestamp=now, bid=bid, ask=ask)}
        desk.feed.quotes.reset_mock()
        await cog.tick(now)
        desk.feed.quotes.assert_awaited_once()
        payload = await desk.read()
        [trade] = payload["trades"]
        assert trade["comparisons"] == payload["trend"]["trades"][0]["comparisons"]
        return trade

    entry = await poll(0, 3.70, 3.74)
    assert entry["plan"]["policy"] == PRIMARY and not entry["plan"]["allow_add"]
    assert set(entry["comparisons"]) == set(CONTROLS) | {"risk30"}
    assert entry["breakout_level"] == 100.3
    confirm_breakout(bars)
    added = await poll(60, 4.10, 4.11)
    assert not added["plan"]["added"]
    assert added["comparisons"]["base20"]["plan"]["added_qty"] == 1
    assert not added["comparisons"]["no_add"]["plan"]["added"]
    armed = await poll(68, 4.20, 4.21)
    assert armed["plan"]["trail_active"] and armed["plan"]["sl"] == 3.57
    closed = await poll(76, 3.56, 3.58)
    assert closed["reason"] == "TRAIL_SL" and closed["exit"] == 3.56
    assert "exit" not in closed["comparisons"]["base20"] and needs_quotes(closed)
    cog = desk.start(reference_equity_usd=Decimal("1000"))
    later = await poll(84, 3.40, 3.42)
    assert later["comparisons"]["base20"]["exit"] == 3.40 and needs_quotes(later)
    final = await poll(92, 2.50, 2.52)
    assert final["comparisons"]["no_add"]["exit"] == 2.50
    assert final["exit"] == closed["exit"] and not needs_quotes(final)
    [first, last] = [m[1] for m in desk.messages if is_action(m)]
    assert "入场" in first.title and "离场" in last.title
    assert "移动 SL" in last.description
    await cog.tick(CLOSE)
    summaries = [m[1] for m in desk.messages if is_summary(m)]
    assert len(summaries) == 2
    for card in summaries:
        assert "已计 1 笔" in card.description and "-4.81%" in card.fields[0].value


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["CALL", "PUT"])
@pytest.mark.parametrize("missing", [False, True])
async def test_only_trend_controls_exit_on_two_adjacent_completed_closes(side, missing):
    is_call = side == "CALL"
    direction = 1 if is_call else -1
    signal = Signal("test", STAMP, side, 100, 100 - 2 * direction, 100 + 2 * direction, 15, "")
    code = BOOK.code if is_call else "US.AMD261218P97500"
    quote = replace(BOOK, code=code, side=side, strike=102.5 if is_call else 97.5)

    def leg(key):
        return {"plan": start_plan(2, targets=premium_targets(), policy=key)}

    legs = {key: leg(key) for key in CONTROLS}
    trade = dict(
        symbol="AMD",
        signal=signal_data(signal),
        entry=2,
        code=code,
        entry_at=NOW.isoformat(),
        breakout_level=100,
        comparisons=legs,
        **leg(PRIMARY),
    )
    state = {"trades": [trade]}
    feed = AsyncMock(spec=FlowQuotes)
    series = []
    for i in (1, 3, 4, 5, 6, 7):
        moment = STAMP + i * MINUTE
        now = moment + timedelta(seconds=30)
        # A missing minute, then a close exactly on the edge must both reset the count.
        price = 100 if i == 4 else 100 - 0.1 * direction
        series.append(Bar(moment, 100, 100.25, 99.75, price, 100))
        stamp = now - MINUTE if i == 6 and missing else now
        feed.quotes.return_value = {code: replace(quote, timestamp=stamp)}
        await advance(
            state,
            {"AMD": series},
            PollQuotes(feed),
            now,
            CLOSE,
            weighted=True,
            quotes_only=True,
            budgeted=True,
        )
        assert "reason" not in trade
        for key, child in legs.items():
            if i < 6 or key not in ("combo20", "trend20", "confirm20"):
                assert "reason" not in child
            else:
                assert child["reason"] == "REVERSAL"
                assert child["trigger"] == (STAMP + 6 * MINUTE).isoformat()
                if missing:
                    assert "exit" not in child and (i == 6 or child["unpriced"])
                else:
                    assert child["exit"] == quote.bid
    finish(state)
    assert trade["unpriced"] and not needs_quotes(trade)
    assert legs["base20"]["unpriced"]
    assert bool(legs["trend20"].get("unpriced")) == missing


@pytest.mark.asyncio
@pytest.mark.parametrize("direction", [1, -1])
@pytest.mark.parametrize(
    "mode,score,reason",
    [
        ("clear", 80, "CONFIRMED"),
        ("weak", 40, "WEAK_SCORE"),
        ("gap", None, "NO_SCORE"),
        ("lost", 80, "LOST_BREAKOUT"),
        ("late", 80, "TOO_LATE"),
        ("thin", 80, "RISK_OR_BOOK"),
        ("jump", 80, "RISK_OR_BOOK"),
        ("wide", 80, "RISK_OR_BOOK"),
        ("invalidated", None, "SL"),
    ],
)
async def test_drawdown_decision_is_silent_one_time_and_causal(direction, mode, score, reason):
    side = "CALL" if direction == 1 else "PUT"
    signal = Signal(
        "trend",
        STAMP,
        side,
        100 + 0.7 * direction,
        100 - direction,
        100 + 3 * direction,
        4 if mode == "late" else 15,
        "",
    )
    code = BOOK.code if direction == 1 else "US.AMD261218P97500"
    quote = replace(
        BOOK,
        code=code,
        side=side,
        strike=100 + 2.5 * direction,
        bid=0.70,
        ask=0.71,
        timestamp=NOW + MINUTE + timedelta(seconds=24),
    )

    def leg(key):
        return {"plan": start_plan(1, targets=premium_targets(), policy=key)}

    controls = {key: leg(key) for key in CONTROLS}
    edge = 100 + direction * (1.5 if mode == "lost" else 0.3)
    trade = dict(
        symbol="AMD",
        signal=signal_data(signal),
        entry=1,
        code=code,
        entry_at=NOW.isoformat(),
        breakout_level=edge,
        comparisons=controls,
        **leg(PRIMARY),
    )
    state = {"trades": [trade]}
    bars = series(both=True)["AMD"]
    bars[-1] = Bar(STAMP, 100, 100.8, 99.2, 100 + 0.7 * direction, 1700)
    start = 100 + direction * 0.65
    end = 100 + direction * (0.15 if mode == "weak" else 1.4)
    bars.append(
        Bar(STAMP + MINUTE, start, max(start, end) + 0.05, min(start, end) - 0.05, end, 4500)
    )
    if mode == "gap":
        del bars[10]
    if mode == "invalidated":
        bars[-1] = replace(bars[-1], high=102, low=98)
    if mode == "thin":
        quote = replace(quote, ask_size=2)
    if mode == "jump":
        quote = replace(quote, bid=0.65, ask=0.66)
    if mode == "wide":
        quote = replace(quote, ask=0.78)
    feed = AsyncMock(spec=FlowQuotes)

    async def tick(q):
        feed.quotes.return_value = {code: q}
        await advance(
            state,
            {"AMD": bars},
            PollQuotes(feed),
            q.timestamp,
            CLOSE,
            weighted=True,
            plan=TREND,
            quotes_only=True,
            budgeted=True,
        )

    await tick(quote)
    candidate = controls["score30"]
    assert trade["exit"] == controls["base30"]["exit"] == quote.bid
    assert not trade["plan"]["added"] and not controls["base30"]["plan"]["added"]
    if mode == "invalidated":
        assert candidate["reason"] == "SL" and "decision" not in candidate
        return
    decision = candidate["decision"]
    assert (decision["score"], decision["reason"]) == (score, reason)
    if mode != "clear":
        assert decision["action"] == "EXIT" and candidate["exit"] == quote.bid
        return
    assert decision["action"] == "ADD" and "reason" not in candidate
    p = candidate["plan"]
    assert p["spent"] == 513 and p["added_qty"] == 3 and p["sl"] == 0.68
    assert p["spent"] - p["sl"] * 600 == pytest.approx(0.35 * 300)
    await tick(quote)
    assert len(p["events"]) == 1
    await tick(replace(quote, timestamp=quote.timestamp + timedelta(seconds=8), bid=0.68))
    assert candidate["exit"] == 0.68 and len(p["events"]) == 1 and not needs_quotes(trade)


@pytest.mark.asyncio
async def test_incomplete_control_records_do_not_block_live_exit(desk):
    desk.feed.bars.return_value = series(both=True)
    await desk.start().tick(NOW)
    state = await desk.read()
    [trade] = state["trades"]
    trade["comparisons"].update(broken={}, base20=None, trail20={"plan": {}})
    now = NOW + timedelta(seconds=30)
    desk.feed.quotes.return_value = {BOOK.code: replace(BOOK, timestamp=now, bid=1.39, ask=1.40)}
    await advance(
        state, {}, PollQuotes(desk.feed), now, CLOSE, weighted=True, quotes_only=True, budgeted=True
    )
    assert trade["reason"] == "PREMIUM_SL" and trade["exit"] == 1.39
    assert trade["comparisons"]["broken"]["unpriced"]
    assert trade["comparisons"]["trail20"]["unpriced"]
    finish(state)
    assert not needs_quotes(trade)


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
            assert channel.name == flow.TRACKER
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
@pytest.mark.parametrize("score", [65, 80])
async def test_graded_breakout_one_observation_then_new_entry_after_restart(desk, score):
    bars = series(both=True)
    bars["AMD"][-61] = replace(bars["AMD"][-61], open=100)
    if score == 65:
        bars["AMD"][-1] = replace(bars["AMD"][-1], high=101)
    desk.feed.bars.return_value = bars

    def append(offset, *values):
        for symbol, rows in bars.items():
            ts = STAMP + offset * MINUTE
            rows.append(Bar(ts, *values) if symbol == "AMD" else replace(rows[-1], ts=ts))

    await desk.start().tick(NOW)
    await desk.start().tick(NOW)
    [alert] = [m for m in desk.messages if "待回踩" in m[1].title]
    assert alert[0] == "flow_radar"
    assert not any(is_action(m) for m in desk.messages)
    state = await desk.read()
    for book in (state, state["trend"]):
        assert not book["trades"] and book["retests"][0]["score"] == score
    desk.feed.quotes.assert_not_awaited()

    append(1, 100.55, 100.69, 100.25, 100.6, 730)
    offset = 1
    if score == 65:
        await desk.start().tick(NOW + MINUTE)
        desk.feed.quotes.assert_not_awaited()
        armed = [m for m in desk.messages if "待二次突破" in m[1].title]
        assert len(armed) == 1 and armed[0][2] == alert[2]
        append(2, 100.6, 100.95, 100.5, 100.72, 900)
        offset = 2
    at = NOW + offset * MINUTE
    desk.feed.quotes.return_value = {BOOK.code: replace(BOOK, timestamp=at)}
    await desk.start().tick(at)
    desk.feed.quotes.assert_awaited_once()
    state = await desk.read()
    for book in (state, state["trend"]):
        [trade] = book["trades"]
        assert trade["entry_rule"] == "retest_v1"
        assert trade["entry_at"] == at.isoformat()
        assert trade["signal"]["ts"] == (STAMP + offset * MINUTE).isoformat()
        assert trade["signal"]["reference"] == bars["AMD"][-1].close
        assert trade["breakout_level"] == 100.3 and trade["breakout_score"] == score
        assert trade["rvol"] == 1.7 and trade["plan"]["policy"] == "risk30"
        assert book["retests"][0]["status"] == "confirmed"
    assert state["receipts"]["entry0"] == state["trend"]["receipts"]["entry0"]
    await desk.start().tick(at + timedelta(seconds=8))
    [action] = [m for m in desk.messages if is_action(m)]
    assert "入场" in action[1].title and "缩量回踩" in str(action[1].to_dict())
    assert [m[1].title for m in desk.messages if m[2] == alert[2]][-1].endswith("已确认")


@pytest.mark.asyncio
async def test_late_retest_render_never_posts_a_stale_entry(desk, monkeypatch):
    bars = series()
    bars["AMD"][-61] = replace(bars["AMD"][-61], open=100)
    desk.feed.bars.return_value = bars
    await desk.start().tick(NOW)
    for symbol, rows in bars.items():
        rows.append(
            Bar(STAMP + MINUTE, 100.55, 100.69, 100.25, 100.6, 730)
            if symbol == "AMD"
            else replace(rows[-1], ts=STAMP + MINUTE)
        )
    at = NOW + MINUTE
    desk.feed.quotes.return_value = {BOOK.code: replace(BOOK, timestamp=at)}
    clock = [0]
    monkeypatch.setattr(flow, "monotonic", lambda: clock[0])
    monkeypatch.setattr(flow, "render_flow_chart", lambda *args: clock.__setitem__(0, 16))
    await desk.start().tick(at)
    ledger = (await desk.read())["trend"]
    assert ledger["trades"][0]["missed_entry"]
    assert ledger["retests"][0]["status"] == "expired"
    assert not any(is_action(m) for m in desk.messages)


@pytest.mark.asyncio
@pytest.mark.parametrize("both", [False, True])
@pytest.mark.parametrize("symbol", ["AMD", "SPY", "QQQ"])
async def test_trend_distinct_ledger_retry_close_and_restart(desk, both, symbol):
    room = flow.TRACKER
    d = desk
    await d.start().wait()
    d.feed.bars.return_value = series(both, symbol)
    book = (
        BOOK
        if symbol == "AMD"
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
    assert sum(is_action(m) for m in d.messages) == 1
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
    [w1_summary] = [m for m in d.messages if is_summary(m) and not is_trend(m)]
    assert trend_summary[0] == flow.TRACKER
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
        posts = [m for m in desk.messages if is_action(m)]
        assert len(posts) == len(expected_ids) + 1
        _, card, mid, _ = posts[-1]
        assert title in card.title and "同一信号" in card.fields[0].name
        assert mid not in expected_ids.values()
        expected_ids[marker] = mid
        # Both an ordinary retry and a fresh process must honor the same stored receipts.
        await cog.tick(now)
        await desk.start(reference_equity_usd=equity).tick(now)
        assert [m[2] for m in desk.messages if is_action(m)] == list(expected_ids.values())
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
    assert plan["remaining"] == 3 and plan["sl"] == 1.0625  # Peak × 85% beats breakeven.
    assert "减 2 张" in tp.description and "余 3 张" in tp.description

    trade, close = await poll(later + timedelta(seconds=16), 1.03, 1.05, "exit0", "离场")
    assert trade["reason"] == "TRAIL_SL" and trade["exit"] == 1.03
    assert "SL" in close.description and "+3.00%" in close.description
    plan = trade["plan"]
    assert plan["remaining"] == 0 and plan["exit_qty"] == 3
    assert [(e["action"], e["qty"]) for e in plan["events"]] == [("ADD", 2), ("TP1", 2)]
    # The final bid is below the new plan basis, but above the original $1 ask.
    await cog.tick(CLOSE)
    await desk.start(reference_equity_usd=equity).tick(CLOSE + MINUTE)
    summaries = [m for m in desk.messages if is_summary(m)]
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
    assert sum(is_action(m) for m in desk.messages) == 1 + added_qty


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
    assert not [m for m in desk.messages if is_action(m)]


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
    assert len([m for m in d.messages if is_summary(m) and not is_trend(m)]) == 1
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
                id=77, author=d.rooms[flow.TRACKER].guild.me, embeds=[flow.trend_trade_card(trade)]
            )

    d.rooms[flow.TRACKER].history = history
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
    assert len([m for m in desk.messages if is_summary(m)]) == 1


@pytest.mark.asyncio
async def test_unsafe_channel_is_blocked_without_rerouting(desk, monkeypatch):
    def restricted(guild, ids, key):
        if key == flow.TRACKER:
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
        ("5000", 500, 1000, 2, False),  # Two more contracts cost more than the first two.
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
    cards = [m[1] for m in desk.messages if is_action(m)]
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
