"""Intraday observations stay independent from production signals, fills and Discord."""

import json
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.bot.cogs import flow
from app.bot.flow_etf_cards import publish_etf
from app.db.models import FlowSession, GuildConfig
from app.db.session import Database
from app.services import flow_etf as etf
from app.services.flow_plan import premium_targets
from app.services.flow_strategy import Bar
from app.services.trading_calendar import ET

OPEN = datetime(2026, 12, 16, 9, 30, tzinfo=ET)
CLOSE = OPEN.replace(hour=16, minute=0)
MIN = timedelta(minutes=1)
BOOK = {"contract": "QQQ 12/17 102C", "bid": 1.98, "ask": 2, "qty": 2}


def series(n, trigger=70, d=1):
    result = []
    for i in range(1, n + 1):
        a = 100 + 0.02 * i + (0.28 if i > trigger else 0)
        c = a + (0.30 if i == trigger else 0.02)
        high, low = c + 0.04, a - 0.03
        if d < 0:
            a, c, high, low = 200 - a, 200 - c, 200 - low, 200 - high
        result.append(Bar(OPEN + i * MIN, a, high, low, c, 2000 if i == trigger else 1000))
    return result


def trigger():
    return etf.warning("QQQ", series(70), CLOSE)


def now(n):
    return OPEN.replace(second=8) + n * MIN


@pytest.mark.parametrize("n,due", [(70, 72), (71, 72), (72, 75)])
@pytest.mark.parametrize("d,symbol", [(1, "QQQ"), (-1, "SPY")])
def test_closed_three_minute_range_excludes_entire_trigger_bucket(n, due, d, symbol):
    rows = series(n, n, d)
    if n > 70:
        rows[69] = replace(rows[69], high=101.8) if d > 0 else replace(rows[69], low=98.2)
    item = etf.warning(symbol, rows, CLOSE)
    assert item["side"] == ("CALL" if d == 1 else "PUT")
    assert item["due"] == (OPEN + due * MIN).isoformat()
    assert item["level"] == pytest.approx(101.44 if d == 1 else 98.56)
    assert item["rvol"] == 2 and item["score"] >= 65
    assert item["bias15"] == ("多" if d == 1 else "空")
    assert item["high15"] == max(b.high for b in rows[45:60])


def test_eligibility():
    assert trigger()
    for symbol in ("GLD", "NVDA", "MSTR"):
        assert not etf.warning(symbol, series(70), CLOSE)
    for n in (20, 135, 351):
        assert not etf.warning("QQQ", series(n, n), CLOSE)
    assert not etf.warning("QQQ", series(70), OPEN + 77 * MIN)
    rows = series(70)
    rows[-1] = replace(rows[-1], volume=1249)
    assert not etf.warning("QQQ", rows, CLOSE)


async def step(state, n, bars=None, second=8):
    await etf.advance_etf(
        state,
        {"QQQ": series(n)} if bars is None else bars,
        AsyncMock(),
        premium_targets(),
        now(n).replace(second=second),
        CLOSE,
    )
    return state["etf_watch"]["events"]


@pytest.mark.asyncio
async def test_gap_stale_future_and_missing_minute_do_not_trigger():
    rows = series(70)
    for data in ([], rows[:-1], rows[1:], rows[:8] + rows[9:], rows + [rows[-1]], series(71)):
        assert not await step({}, 70, {"QQQ": data})
    assert not await step({}, 70, second=26)
    assert not await step({"trades": [{"symbol": "QQQ"}]}, 70)
    assert not await step({"trend": {"trades": [{"symbol": "QQQ"}]}}, 70)
    assert await step({"trades": [{"symbol": "QQQ", "opening_shadow": True}]}, 70)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["unpriced", "failure", "tie", "official", "no_receipt", "late", "gap"]
)
async def test_close_checked_once_on_original_level_without_backfill(monkeypatch, case):
    screen = AsyncMock(return_value=None)
    monkeypatch.setattr(etf, "screen_etf", screen)
    if case == "failure":
        screen.side_effect = TimeoutError
    state = {}
    (item,) = await step(state, 70)
    if case != "no_receipt":
        state["receipts"] = {etf.marker(item): 1}
    if case == "official":
        state["trades"] = [{"symbol": "QQQ"}]
    data = series(72)
    if case == "tie":
        data[-1] = replace(data[-1], low=item["level"], close=item["level"])
    if case == "gap":
        data.pop(1)
    await step(state, 72, {"QQQ": data}, second=26 if case == "late" else 9)
    await step(state, 73)
    assert item["status"] == {
        "official": "official",
        "tie": "failed",
        "unpriced": "unpriced",
        "failure": "unpriced",
    }.get(case, "expired")
    assert screen.await_count == int(case in {"failure", "unpriced"})
    assert "option" not in item


@pytest.mark.asyncio
async def test_cooldown_and_daily_cap():
    state = {}
    (item,) = await step(state, 70)
    item.update(status="failed")
    assert len(await step(state, 80, {"QQQ": series(80, 80)})) == 1
    for n in (85, 100, 115):
        history = await step(state, n, {"QQQ": series(n, n)})
        history[-1].update(status="failed")
    assert len(history) == 3
    assert history[-1]["ts"] == (OPEN + 100 * MIN).isoformat()


@pytest.mark.asyncio
async def test_late_or_missing_receipts_never_create_orphan_notifications():
    item = trigger()
    key = etf.marker(item)
    state = {"etf_watch": {"events": [item]}, "receipts": {}}
    send = AsyncMock()
    await publish_etf(state, send, lambda: now(71))
    send.assert_not_awaited()
    item.update(status="confirmed", option=BOOK)
    await publish_etf(state, send, lambda: now(72))
    send.assert_not_awaited()
    state["receipts"][key] = 123
    await publish_etf(state, send, lambda: now(73))
    assert send.await_count == 1 and send.await_args.kwargs["silent"]
    assert send.await_args.args[1] == key and item["status"] == "expired"
    state["receipts"][key] = "deleted"
    await publish_etf(state, send, lambda: now(74))
    assert send.await_count == 1


@pytest.mark.asyncio
async def test_private_warning_confirm_and_bid_samples_persist_across_restart(monkeypatch):
    db = Database("sqlite+aiosqlite:///:memory:")
    async with db.engine.begin() as conn:
        await conn.run_sync(GuildConfig.__table__.create)
        await conn.run_sync(FlowSession.__table__.create)
    bot = MagicMock()
    bot.get_guild.return_value = SimpleNamespace(id=1)
    calls = []

    async def deliver(channel, card, **options):
        assert channel == "flow_market"
        calls.append((card.title, options["existing"], options.get("silent", False)))
        return SimpleNamespace(id=options["existing"] or len(calls))

    monkeypatch.setattr(flow, "private_room", lambda guild, ids, key: key)
    monkeypatch.setattr(flow, "deliver", deliver)
    screen = AsyncMock(return_value=BOOK)
    sample = AsyncMock(side_effect=[2.20, 1.80])
    monkeypatch.setattr(etf, "screen_etf", screen)
    monkeypatch.setattr(etf, "follow_etf", sample)
    try:
        async with db.session() as session:
            session.add(
                FlowSession(
                    guild_id=1,
                    session_date=OPEN.date(),
                    payload={"trades": [], "trend": {"delivery": "channels", "trades": []}},
                )
            )
            await session.commit()
        for n in (70, 70, 71, 72, 72, 77, 77, 87, 87):
            feed = AsyncMock()
            cog = flow.FlowCog(bot, db, {"guild_id": 1}, feed, trend_enabled=True, etf_enabled=True)
            await cog.publish(OPEN.date(), {"QQQ": series(n)}, now(n), dashboard=False, poll=feed)
        async with db.session() as session:
            state = (await session.get(FlowSession, (1, OPEN.date()))).payload
        assert not state["trades"] and not state["trend"]["trades"]
        assert calls == [
            ("QQQ · 看涨 · 待确认", None, False),
            ("QQQ · 看涨 · 已确认", None, False),
            ("QQQ · 看涨 · 观察已确认", 1, True),
        ]
        (item,) = state["etf_watch"]["events"]
        assert json.loads(json.dumps(item, allow_nan=False)) == item
        assert item["samples"]["5"]["change"] == pytest.approx(0.10)
        assert item["samples"]["15"]["change"] == pytest.approx(-0.10)
        assert screen.await_count == 1 and sample.await_count == 2
        assert screen.await_args.args[3].reference == series(72)[-1].close
        assert all(x.args[1] == BOOK for x in sample.await_args_list)
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_samples_not_reconstructed_after_stall_or_provider_failure(monkeypatch):
    item = trigger() | {"status": "confirmed", "option": BOOK}
    state = {"etf_watch": {"events": [item]}, "receipts": {etf.marker(item) + "_confirm": 10}}
    sample = AsyncMock(side_effect=TimeoutError)
    monkeypatch.setattr(etf, "follow_etf", sample)
    await step(state, 78, {})
    await step(state, 87, {})
    assert sample.await_count == 1
    assert all(s["change"] is None and s["bid"] is None for s in item["samples"].values())
