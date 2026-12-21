"""Full quote-only transition and two simultaneous hidden reference strategies."""

from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.bot.cogs import flow
from app.db.models import FlowSession, GuildConfig
from app.db.session import Database
from app.integrations.flow_quotes import OptionQuote, PollQuotes
from app.services.flow import EQUITY_RULE, ETF_RULE, LIVE_ETFS
from app.services.flow_etf import advance_etf, marker, reconcile_entries
from app.services.flow_plan import CONTROLS, premium_targets
from app.services.flow_strategy import Bar
from app.services.trading_calendar import ET

OPEN = datetime(2026, 12, 16, 9, 30, tzinfo=ET)
CLOSE = OPEN.replace(hour=16, minute=0)
EXPIRY = date(2026, 12, 17)
MIN = timedelta(minutes=1)


def bars(n, d=1):
    rows = []
    for i in range(1, n + 1):
        start = 100 + 0.02 * i + (0.28 if i > 70 else 0)
        end = start + (0.30 if i == 70 else 0.02)
        top, low = end + 0.04, start - 0.03
        if d < 0:
            start, end, top, low = 200 - start, 200 - end, 200 - low, 200 - top
        # Make the volume spike the first break of the opening range as well.
        if i == 1:
            top, low = 101.55, 98.45
        rows.append(Bar(OPEN + i * MIN, start, top, low, end, 2000 if i == 70 else 1000))
    return rows


def snapshot(n, symbol="QQQ", d=1):
    t = OPEN.replace(second=8) + n * MIN
    side, strike = ("CALL", 102) if d == 1 else ("PUT", 98)
    code = f"US.{symbol}261217{side[0]}{strike}000"
    bid = {70: 1.59, 73: 1.81, 74: 0.9}.get(n, 1.49)
    return OptionQuote(
        code,
        bid,
        round(bid + 0.01, 2),
        t,
        symbol,
        EXPIRY,
        strike,
        side,
        delta=d * 0.5,
        theta=-0.2,
        bid_size=10,
        ask_size=10,
        received_at=t,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("symbol,d", [("QQQ", 1), ("SPY", -1), ("NVDA", 1), ("ANT", -1)])
async def test_full_switch_restart_adjustment_exit_and_close(monkeypatch, symbol, d):
    db = Database("sqlite+aiosqlite:///:memory:")
    async with db.engine.begin() as conn:
        await conn.run_sync(GuildConfig.__table__.create)
        await conn.run_sync(FlowSession.__table__.create)
    bot = MagicMock()
    bot.get_guild.return_value = SimpleNamespace(id=1)
    feed = AsyncMock()
    feed.expirations.return_value = (EXPIRY,)
    posts = []

    async def send(channel, card, existing=None, **options):
        posts.append((channel, card, existing))
        return SimpleNamespace(id=existing or len(posts))

    monkeypatch.setattr(flow, "private_room", lambda g, ids, key: key)
    monkeypatch.setattr(flow, "deliver", send)
    monkeypatch.setattr(flow.FlowCog, "_daily_radar", AsyncMock(return_value=("ANT",)))
    stock = symbol not in LIVE_ETFS
    room = "flow_radar" if stock else "flow_market"
    rule = EQUITY_RULE if stock else ETF_RULE

    def cog():
        return flow.FlowCog(
            bot,
            db,
            {"guild_id": 1},
            feed,
            trend_enabled=True,
            etf_enabled=True,
            opening_enabled=True,
        )

    async def tick(n):
        quote = snapshot(n, symbol, d)
        feed.bars.return_value = {symbol: bars(n, d)}
        feed.quotes.return_value = {quote.code: quote}
        await cog().tick(quote.timestamp)
        async with db.session() as session:
            return (await session.get(FlowSession, (1, OPEN.date()))).payload

    try:
        state = await tick(70)
        (item,) = state["etf_watch"]["events"]
        assert item["live"] and item["status"] == "pending"
        assert posts[0][0] == room and "待确认" in posts[0][1].title
        assert not any(p[1].title.startswith("入场") for p in posts)
        for book in (state, state["trend"]):
            (hidden,) = book["trades"]
            assert hidden["etf_shadow"] and hidden["entry"] == 1.6
        assert feed.quotes.await_count == 1
        for n in (70, 71, 72, 72):
            state = await tick(n)
        (item,) = state["etf_watch"]["events"]
        assert item["status"] == "official" and item["entry_index"] == 1
        trade = state["trend"]["trades"][1]
        assert trade["entry_rule"] == rule
        assert trade["entry"] == 1.50 and trade["signal"]["reference"] == bars(72, d)[-1].close
        assert trade["breakout_level"] == item["level"]
        assert trade["plan"]["policy"] == "risk30" and trade["plan"]["sl"] == 1.05
        assert set(trade["comparisons"]) == set(CONTROLS) | {"risk30"}
        assert state["trend"]["receipts"]["entry1"] and "entry0" not in state["trend"]["receipts"]
        assert "entry0" not in state["receipts"]
        assert [(ch, old) for ch, c, old in posts if c.title.startswith("入场")] == [
            (flow.TRACKER, None)
        ]
        assert [(ch, old) for ch, c, old in posts if "已确认" in c.title] == [(room, 1)]
        for n in (73, 73, 74, 74, 77, 87):
            state = await tick(n)
        trade = state["trend"]["trades"][1]
        assert trade["exit"] == 0.9 and trade["reason"] == "TRAIL_SL"
        assert [e["action"] for e in trade["plan"]["events"]] == ["TP1"]
        for title in ("入场", "TP1", "离场"):
            assert sum(c.title.startswith(title) for _, c, _ in posts) == 1
        assert state["etf_watch"]["events"][0]["samples"]["15"]["bid"] == 1.49
        await cog().tick(CLOSE)
        await cog().tick(CLOSE + MIN)
        async with db.session() as session:
            state = (await session.get(FlowSession, (1, OPEN.date()))).payload
        review = state["etf_watch"]["review"]
        groups = review["equities" if stock else "groups"]
        assert not any(g["samples"] for g in review["groups" if stock else "equities"].values())
        assert set(groups) == {rule, "first_shadow", "trend_shadow"}
        assert all(g["samples"] == 1 and g["fees_usd"] > 0 for g in groups.values())
        assert groups[rule]["net_win_pct"] == 0
        assert not cog()._needs_close(state)
        assert not state["receipts"].get("daily")
        assert state["trend"]["receipts"]["daily"]
        assert not any("黑盒" in str(card.to_dict()) for _, card, _ in posts)
    finally:
        await db.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "legacy",
        "no_book",
        "wide",
        "no_receipt",
        "overlap",
        "cooldown",
        "losses",
        "same_side",
        "late",
        "missing",
    ],
)
async def test_confirmation_does_not_bypass_gates(case):
    state = {"trades": [], "trend": {"trades": [], "delivery": "channels"}, "receipts": {}}
    source = AsyncMock()
    source.expirations.return_value = (EXPIRY,)
    targets = premium_targets()
    await advance_etf(
        state,
        {"QQQ": bars(70)},
        PollQuotes(source),
        targets,
        snapshot(70).timestamp,
        CLOSE,
        live=case != "legacy",
    )
    (item,) = state["etf_watch"]["events"]
    if case != "no_receipt":
        state["receipts"][marker(item)] = 10
    q = snapshot(72)
    if case == "wide":
        from dataclasses import replace

        q = replace(q, bid=0.2)
    if case in {"cooldown", "overlap", "losses", "same_side"}:
        for j in range(2 if case in {"losses", "same_side"} else 1):
            at = OPEN + (10 + 20 * j) * MIN
            old = dict(symbol="QQQ", signal={"direction": "CALL"}, entry_at=at.isoformat(), entry=2)
            if case != "overlap":
                end = OPEN + 71 * MIN if case == "cooldown" else at + 2 * MIN
                old.update(
                    exit=1 if case == "losses" else 3, reason="TIME", exit_at=end.isoformat()
                )
            state["trades"].append(old)
    source.quotes.return_value = {} if case == "no_book" else {q.code: q}
    now = q.timestamp.replace(second=26) if case == "late" else q.timestamp
    await advance_etf(
        state,
        {"QQQ": bars(72)[1:] if case == "missing" else bars(72)},
        PollQuotes(source),
        targets,
        now,
        CLOSE,
        live=True,
    )
    await advance_etf(
        state, {"QQQ": bars(73)}, PollQuotes(source), targets, now + MIN, CLOSE, live=True
    )
    assert item["status"] in ("blocked", "unpriced", "expired")
    assert not state["trend"]["trades"]
    assert source.quotes.await_count == int(case in {"no_book", "wide"})


def test_only_entry_receipt_acknowledges_official_and_missed_alert_expires():
    item = {"status": "sending", "live": True, "entry_index": 0}
    state = {"etf_watch": {"events": [item]}, "trend": {"trades": [{}], "receipts": {}}}
    reconcile_entries(state)
    assert item["status"] == "sending"
    state["trend"]["trades"][0]["missed_entry"] = True
    reconcile_entries(state)
    assert item["status"] == "expired"


@pytest.mark.asyncio
async def test_gold_cannot_start_an_opening_shadow_or_a_signal_from_cached_bars():
    feed = AsyncMock()
    feed.expirations.return_value = (EXPIRY,)
    q = snapshot(70, "GLD")
    feed.quotes.return_value = {q.code: q}
    state = {}
    cog = flow.FlowCog(
        None, None, {}, feed, trend_enabled=True, etf_enabled=True, opening_enabled=True
    )
    await cog._advance_plans(state, {"GLD": bars(70)}, q.timestamp, CLOSE)
    assert not state["etf_watch"]["events"]
    assert "GLD" not in cog._opening
    for book in (state, state["trend"]):
        assert not book["trades"] and not book.get("retests")
        assert "GLD" not in book["coverage"]
    feed.expirations.assert_not_awaited()
    feed.quotes.assert_not_awaited()
