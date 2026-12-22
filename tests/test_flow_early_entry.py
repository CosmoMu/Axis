"""Closed-bar fixtures. No Discord, database or external quote requests."""

import json
from dataclasses import replace
from datetime import date, datetime, timedelta
from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.bot.cogs import flow
from app.bot.flow_etf_cards import publish_etf
from app.db.models import FlowSession, GuildConfig
from app.db.session import Database
from app.integrations.flow_quotes import FlowQuotes, OptionQuote, PollQuotes
from app.services.flow import EQUITY_RULE, ETF_RULE, LIVE_ETFS
from app.services.flow_etf import advance_etf, marker, reconcile_entries, sample_delivered
from app.services.flow_plan import PRIMARY, premium_targets
from app.services.flow_strategy import Bar
from app.services.flow_universe import session_symbols
from app.services.trading_calendar import ET

pytestmark = pytest.mark.asyncio
OPEN = datetime(2026, 12, 16, 9, 30, tzinfo=ET)
CLOSE = OPEN.replace(hour=16, minute=0)
MIN = timedelta(minutes=1)
EXPIRY = date(2026, 12, 17)


def _state():
    return dict(trades=[], trend=dict(trades=[], delivery="channels", receipts={}), receipts={})


def _series(n, trigger=70, d=1):
    rows = []
    for i in range(1, n + 1):
        o = 100 + 0.02 * i + (0.28 if i > trigger else 0)
        c = o + (0.30 if i == trigger else 0.02)
        high, low = c + 0.04, o - 0.03
        if d < 0:
            o, c, high, low = 200 - o, 200 - c, 200 - low, 200 - high
        rows.append(Bar(OPEN + i * MIN, o, high, low, c, 2000 if i == trigger else 1000))
    return rows


def _quote(n=70, symbol="QQQ", d=1):
    now = OPEN + n * MIN + timedelta(seconds=8)
    strike, side = (102, "CALL") if d == 1 else (98, "PUT")
    return OptionQuote(
        f"US.{symbol}261217{side[0]}{strike}000",
        1.59,
        1.60,
        now,
        symbol,
        EXPIRY,
        strike,
        side,
        delta=d * 0.5,
        theta=-0.2,
        received_at=now,
        bid_size=10,
        ask_size=10,
    )


def _poll(quote):
    source = AsyncMock(spec=FlowQuotes)
    source.expirations.return_value = (EXPIRY,)
    source.quotes.return_value = {quote.code: quote} if quote else {}
    return PollQuotes(source)


async def _advance(state, feed, n=70, symbol="QQQ", d=1, trigger=70, **kwargs):
    await advance_etf(
        state,
        {symbol: _series(n, trigger, d)},
        feed,
        premium_targets(),
        OPEN + n * MIN + timedelta(seconds=8),
        CLOSE,
        live=kwargs.pop("live", True),
        early_entry=kwargs.pop("early_entry", True),
        **kwargs,
    )


async def _status(state, when):
    calls = []

    async def send(room, key, card, *, slot, silent):
        calls.append((room, key, card, silent))
        state["receipts"][key] = 51
        state["receipts"][key + "_slot"] = slot

    await publish_etf(state, send, lambda: when)
    return calls


@pytest.mark.parametrize(
    "symbol,d,n", [("QQQ", 1, 70), ("SPY", -1, 72), ("NVDA", -1, 71), ("ANT", 1, 70)]
)
async def test_warning_enters_at_trigger_without_warning_receipt_and_never_reenters(symbol, d, n):
    state = _state()
    quote = _quote(n, symbol, d)
    feed = _poll(quote)
    with session_symbols(("ANT",)):
        await _advance(state, feed, n, symbol, d, n)
        (item,) = state["etf_watch"]["events"]
        (trade,) = state["trend"]["trades"]
        assert item["entry_timing"] == trade["entry_timing"] == "warning_v2"
        assert item["status"] == "sending" and item["entry_index"] == 0
        assert item["resolved_at"] == item["ts"] == trade["signal"]["ts"]
        assert item["due"] > item["ts"]
        assert trade["entry_at"] == quote.timestamp.isoformat() and trade["entry"] == quote.ask
        assert trade["entry_bid"] == quote.bid and trade["signal"]["reference"] == item["price"]
        assert trade["entry_rule"] == (ETF_RULE if symbol in LIVE_ETFS else EQUITY_RULE)
        assert trade["plan"]["policy"] == PRIMARY and trade["breakout_level"] == item["level"]
        assert "3 分钟收盘确认" not in trade["signal"]["reason"]
        assert "1 分钟放量触发" in trade["signal"]["reason"]
        assert not state["receipts"] and not await _status(state, quote.timestamp)
        state["trend"]["receipts"]["entry0"] = 101
        reconcile_entries(state)
        assert item["status"] == "official"
        ((room, key, card, silent),) = await _status(state, quote.timestamp)
        assert room == ("flow_market" if symbol in LIVE_ETFS else "flow_radar")
        assert silent and key == marker(item)
        assert "交易信号" in card.description and "3 分钟" not in str(card.to_dict())
        assert quote.code not in str(card.to_dict())
        for minute in range(n, n + 5):
            state = json.loads(json.dumps(state))
            await _advance(state, feed, minute, symbol, d, n)
            assert not await _status(state, OPEN + minute * MIN)
        assert len(state["trend"]["trades"]) == len(state["etf_watch"]["events"]) == 1
        feed.source.quotes.assert_awaited_once()


@pytest.mark.parametrize("failure", ["absent", "stale", "spread", "timeout", "deadline"])
async def test_warning_without_fresh_screen_never_borrows_future_book(failure):
    state = _state()
    quote = _quote()
    book = {
        "absent": None,
        "stale": _quote(69),
        "spread": replace(quote, bid=0.3),
    }.get(failure, quote)
    feed = _poll(book)
    if failure == "timeout":
        feed.source.quotes.side_effect = TimeoutError()
    await _advance(state, feed, started=monotonic() - (9 if failure == "deadline" else 0))
    (item,) = state["etf_watch"]["events"]
    assert item["status"] == ("expired" if failure == "deadline" else "unpriced")
    assert not state["trend"]["trades"] and "option" not in item
    ((room, _, card, silent),) = await _status(state, quote.timestamp)
    assert silent and room == "flow_market" and "已跳过" in card.title
    assert "3 分钟" not in card.description and "交易信号" not in card.description
    assert any(word in card.description for word in ("报价", "错过"))
    later = _poll(_quote(72))
    for n in (70, 71, 72, 73):
        await _advance(state, later, n)
        assert not await _status(state, OPEN + n * MIN)
    later.source.quotes.assert_not_awaited()
    assert not state["trend"]["trades"]


async def test_switch_retires_old_pending_without_backfilling_or_stopping_existing_trades():
    state = _state()
    feed = _poll(_quote(72))
    await _advance(state, feed, early_entry=False)
    (item,) = state["etf_watch"]["events"]
    assert item["status"] == "pending" and "entry_timing" not in item
    state["receipts"][marker(item)] = 14
    existing = dict(symbol="MSFT", entry_at=(OPEN + 60 * MIN).isoformat())
    state["trend"]["trades"].append(existing)
    await _advance(state, feed, 71)
    assert item["status"] == "expired"
    ((_, key, card, silent),) = await _status(state, OPEN + 71 * MIN)
    assert silent and key == marker(item) and "旧预警不补发入场" in card.description
    await _advance(state, feed, 72)
    assert state["trend"]["trades"] == [existing]
    feed.source.quotes.assert_not_awaited()


@pytest.mark.parametrize("barrier", ["observation", "active", "cooldown", "session", "late"])
async def test_immediate_entry_does_not_bypass_live_or_risk_checks(barrier):
    state = _state()
    feed = _poll(_quote())
    if barrier in {"active", "cooldown"}:
        old = dict(
            symbol="QQQ",
            entry_at=(OPEN + 60 * MIN).isoformat(),
            signal=dict(direction="CALL"),
            entry=1.0,
        )
        if barrier == "cooldown":
            old.update(exit_at=(OPEN + 69 * MIN).isoformat(), exit=1.1, reason="TIME")
        state["trades"].append(old)
    if barrier == "session":
        state["trend"]["finished"] = True
    if barrier == "late":
        await advance_etf(
            state,
            {"QQQ": _series(70)},
            feed,
            premium_targets(),
            OPEN + 70 * MIN + timedelta(seconds=26),
            CLOSE,
            live=True,
            early_entry=True,
        )
    else:
        await _advance(state, feed, live=barrier != "observation")
    assert not state["trend"]["trades"]
    feed.source.quotes.assert_not_awaited()


async def test_warning_follow_up_samples_start_at_real_signal_time():
    state = _state()
    await _advance(state, _poll(_quote()))
    state["trend"]["receipts"]["entry0"] = 10
    reconcile_entries(state)
    (item,) = state["etf_watch"]["events"]
    for delay in (5, 15):
        quote = _quote(70 + delay)
        await sample_delivered(state, _poll(quote), quote.timestamp)
        point = item["samples"][str(delay)]
        assert point["bid"] == quote.bid
        assert point["minute"] == (OPEN + (70 + delay) * MIN).isoformat()


@pytest.mark.parametrize("available", [True, False])
async def test_channel_entry_precedes_silent_status_and_never_replays_at_old_due(
    monkeypatch, available
):
    db = Database("sqlite+aiosqlite:///:memory:")
    async with db.engine.begin() as conn:
        await conn.run_sync(GuildConfig.__table__.create)
        await conn.run_sync(FlowSession.__table__.create)
    bot = MagicMock()
    bot.get_guild.return_value = SimpleNamespace(id=1)
    source = _poll(None).source
    posts = []

    async def deliver(room, card, *, existing=None, silent=False, **kwargs):
        posts.append((room, card, existing, silent))
        return SimpleNamespace(id=existing or len(posts))

    monkeypatch.setattr(flow, "private_room", lambda guild, ids, key: key)
    monkeypatch.setattr(flow, "deliver", deliver)
    monkeypatch.setattr(flow, "render_flow_chart", lambda *args: b"mock")
    monkeypatch.setattr(flow.FlowCog, "_daily_radar", AsyncMock(return_value=()))
    try:
        for n in (70, 70, 71, 72, 72):
            cog = flow.FlowCog(
                bot,
                db,
                {"guild_id": 1},
                source,
                trend_enabled=True,
                etf_enabled=True,
                multi_only=True,
                early_entry=True,
            )
            quote = _quote(n)
            source.bars.return_value = {"QQQ": _series(n)}
            # On a missed trigger the old confirmation minute still has a valid book.
            source.quotes.return_value = {quote.code: quote} if available or n > 70 else {}
            await cog.tick(quote.timestamp)
            entries = [p for p in posts if p[1].title.startswith("入场")]
            statuses = [p for p in posts if p[1].title.startswith("QQQ ·")]
            assert len(entries) == int(available)
            assert len(statuses) == 1
            room, card, previous, silent = statuses[0]
            assert room == "flow_market" and silent and previous is None
            assert "3 分钟" not in card.description
            if available:
                assert entries[0][0] == flow.TRACKER and posts.index(entries[0]) < posts.index(
                    statuses[0]
                )
                assert "3 分钟收盘确认" not in str(entries[0][1].to_dict())
            else:
                assert "已跳过" in card.title
    finally:
        await db.dispose()
