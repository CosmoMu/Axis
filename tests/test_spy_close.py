import asyncio
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
import pytest_asyncio

from app.bot import spy_close_board as board
from app.bot.cogs.flow import FlowCog
from app.db.models import FlowSession, GuildConfig
from app.db.session import Database
from app.integrations.flow_quotes import FlowQuotes
from app.integrations.spy_close_quotes import SpyCloseDataError
from app.market_intelligence.gex_explorer.engine import build_gex_snapshot
from app.market_intelligence.gex_explorer.models import GexOptionContract, OptionSide
from app.services.flow_strategy import Bar
from app.services.spy_close import cycle, estimate
from app.services.spy_direction import forecast
from app.services.trading_calendar import ET

OPEN = datetime(2026, 12, 18, 9, 30, tzinfo=ET)
END = OPEN.replace(hour=16, minute=0)
MIN = timedelta(minutes=1)


def bars(n=30, step=0.1, start=OPEN):
    price = 100 - step * n
    out = []
    for i in range(1, n + 1):
        nxt = price + step
        out.append(Bar(start + i * MIN, price, max(price, nxt), min(price, nxt), nxt, 100))
        price = nxt
    return tuple(out)


def snapshot(series, calls=30, puts=10):
    ts = series[-1].ts
    contracts = tuple(
        GexOptionContract(f"SPY_{k}_{side}", ts.date(), k, side, weight * m, 0.2)
        for side, weight in ((OptionSide.CALL, calls), (OptionSide.PUT, puts))
        for k, m in ((99, 1), (100, 2), (101, 4))
    )
    return build_gex_snapshot("SPY", series[-1].close, contracts, ts)


def test_open_half_day_and_holiday_clock():
    assert cycle(OPEN + 4 * MIN, END) is None
    assert cycle(OPEN + 9 * MIN, END) == OPEN + 5 * MIN
    assert cycle(END, END) is None
    early = datetime(2026, 11, 27, 13, tzinfo=ET)
    assert cycle(early - MIN, early) == early - 5 * MIN
    assert cycle(early, early) is None
    weekend = END + timedelta(days=1)
    assert cycle(weekend - 5 * MIN, weekend) is None


@pytest.mark.parametrize("length", [15, 30])
@pytest.mark.parametrize("step,bias", [(0.1, "偏多"), (-0.1, "偏空")])
def test_direction_requires_short_pullback_against_15m(length, step, bias):
    series = bars(length, step)
    stamp = series[-1].ts
    assert forecast(series, stamp, END).bias == "中性"
    last = series[-1]
    price = last.close - 7 * step
    changed = (
        *series[:-1],
        replace(last, close=price, low=min(last.low, price), high=max(last.high, price)),
    )
    view = forecast(changed, stamp, END)
    assert view.bias == bias
    assert view.until == stamp + 5 * MIN and view.asof == stamp
    assert (view.low, view.high) == (
        min(b.low for b in changed[-5:]),
        max(b.high for b in changed[-5:]),
    )
    assert (
        forecast(changed[:-1] + (replace(changed[-1], close=series[-2].close),), stamp, END).bias
        == "中性"
    )


def test_direction_needs_fresh_contiguous_minutes_and_a_full_horizon():
    early = datetime(2026, 11, 27, 13, tzinfo=ET)
    rows = bars(210, start=early - 210 * MIN)
    stamp = early - 5 * MIN
    assert forecast(rows[:-5], stamp, early).until == early
    assert forecast(rows[:-4], stamp + MIN, early) is None
    assert forecast(rows, stamp, early) is None
    assert forecast(rows[:-12] + rows[-11:-5], stamp, early) is None
    assert forecast(rows[:10], rows[9].ts, early) is None
    assert forecast((*rows[:-6], replace(rows[-6], close=float("nan"))), stamp, early) is None


def test_proximity_and_bounded_magnet_or_no_tilt():
    series = bars()
    base = snapshot(series)
    mixed = estimate(series, snapshot(series, 10, 10), END)
    assert mixed.center == 100
    result = estimate(series, replace(base, gamma_magnet=101), END)
    assert 100 < result.center < 101
    assert result.upper - result.lower < mixed.upper - mixed.lower
    for magnet in (None, 150, 100.75):
        assert estimate(series, replace(base, gamma_magnet=magnet), END).center == 100


def test_negative_gex_requires_agreeing_momentum_and_is_not_bearish():
    for step, direction in ((0.1, 1), (-0.1, -1)):
        series = bars(step=step)
        result = estimate(series, snapshot(series, 5, 20), END)
        mixed = estimate(series, snapshot(series, 10, 10), END)
        assert (result.center - 100) * direction > 0
        assert result.upper - result.lower > mixed.upper - mixed.lower
    short = bars(n=5)
    assert estimate(short, snapshot(short, 5, 20), END).center == 100
    late = bars(n=385)
    final = estimate(late, snapshot(late, 10, 10), END)
    assert final.upper - final.lower < mixed.upper - mixed.lower


def test_reject_other_product_out_of_sync_or_missing_prices():
    series = bars()
    base = snapshot(series)
    expiry = replace(base.expirations[0], expiration=(END + 5 * timedelta(days=1)).date())
    for wrong in (
        replace(base, ticker="QQQ"),
        replace(base, timestamp_et=base.timestamp_et - MIN),
        replace(base, spot=999),
        replace(base, expirations=(expiry,)),
        replace(base, exposure_basis="volume"),
        replace(base, net_gex=float("nan")),
    ):
        with pytest.raises(ValueError):
            estimate(series, wrong, END)
    for bad in (series[:6] + series[7:], series[:-1], series[1:], bars(step=0)):
        with pytest.raises(ValueError):
            estimate(bad, base, END)


def test_shared_snapshot_reservation_leaves_trade_capacity():
    feed = FlowQuotes("localhost", 11111, sdk=True)
    with feed._lock:
        assert not feed.reserve_background_snapshot()
    assert all(feed.reserve_background_snapshot() for _ in range(12))
    assert not feed.reserve_background_snapshot()


@pytest_asyncio.fixture
async def desk(monkeypatch):
    db = Database("sqlite+aiosqlite:///:memory:")
    async with db.engine.begin() as conn:
        await conn.run_sync(GuildConfig.__table__.create)
        await conn.run_sync(FlowSession.__table__.create)
    async with db.session() as s:
        s.add(
            FlowSession(
                guild_id=1, session_date=OPEN.date(), payload={"receipts": {"flow_market": 19}}
            )
        )
        await s.commit()
    bot = MagicMock()
    bot.user.id = 21
    channel = SimpleNamespace(id=7)
    ids = {"guild_id": 1, "channels": {"flow_market": 7}}

    def private_room(g, i, key):
        assert i == ids and key == "flow_market"
        return channel

    monkeypatch.setattr(board, "private_room", private_room)
    now = [OPEN + 30 * MIN + timedelta(seconds=7)]
    monkeypatch.setattr(board, "_now", lambda: now[0])
    monkeypatch.setattr(board.spy_close_delivery, "upsert", AsyncMock(return_value=51))
    monkeypatch.setattr(board.spy_close_delivery, "bump", AsyncMock(return_value=52))
    quotes = AsyncMock()
    quotes.volumes = MagicMock(return_value={})
    quotes.fetch.return_value = snapshot(bars())
    cog = FlowCog(bot, db, ids, SimpleNamespace(), spy_close=quotes)
    try:
        yield cog.spy_close, now
    finally:
        await cog.spy_close.close()
        await db.dispose()


async def read_saved(b):
    async with b.db.session() as s:
        data = (await s.get(FlowSession, (1, OPEN.date()))).payload
        assert data["receipts"] == {"flow_market": 19}
        return data["spy_close"]


@pytest.mark.asyncio
async def test_one_update_per_slot_restart_and_stale_removal(desk):
    b, now = desk
    send = board.spy_close_delivery.upsert
    b.schedule(bars(), now[0], END, {})
    b.schedule(bars(), now[0], END, {})
    await b._update
    saved = await read_saved(b)
    assert saved["message_id"] == 51 and set(saved["history"]) == {"10:00"}
    _, card, image = send.await_args.args
    assert "更新于 10:00:07 ET" in card.description and "GEX" in card.description
    assert "超短方向 · 中性" in card.description and "10:00–10:05 ET" in card.description
    batch = board.forecasts(bars(), snapshot(bars()), END, None, {}, {})
    baseline = board._card(now[0], END, snapshot(bars()), batch.estimates[saved["latest"]["model"]])
    assert card.description.startswith(baseline.description + "\n")
    assert card.description.count("\n") == baseline.description.count("\n") + 1
    assert card.description.splitlines()[-1].startswith("**超短方向")
    assert image == board.spy_close_chart.render(
        snapshot(bars()),
        saved["latest"]["center"],
        saved["latest"]["lower"],
        saved["latest"]["upper"],
    )
    assert saved["history"]["10:00"]["direction_5m"] == saved["latest"]["direction_5m"]
    assert saved["latest"]["direction_5m"]["bias"] == "中性"
    assert saved["latest"]["direction_5m"]["until"] == (OPEN + 35 * MIN).isoformat()
    assert image.startswith(b"\x89PNG")
    b._last = None
    b.schedule(bars(31), now[0] + MIN, END, saved)
    assert b._last == OPEN + 30 * MIN
    b.quotes.fetch.assert_awaited_once()
    now[0] += 5 * MIN
    b.quotes.fetch.return_value = snapshot(bars(35))
    b.schedule(bars(35), now[0], END, saved)
    await b._update
    assert "较上次" in send.await_args.args[1].description
    now[0] += 5 * MIN
    b.quotes.fetch.side_effect = SpyCloseDataError("QUOTE_MISSING")
    b.schedule(bars(40), now[0], END, await read_saved(b))
    await b._update
    _, paused, image = send.await_args.args
    assert "暂停" in paused.description and "预估收盘" not in paused.description
    assert (
        "超短方向" not in paused.description
        and "direction_5m" not in (await read_saved(b))["latest"]
    )
    assert image is None and len((await read_saved(b))["history"]) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["SPY_0DTE_COVERAGE_INSUFFICIENT", "SPY_0DTE_EXPOSURE_INVALID"])
async def test_direction_survives_only_options_data_gap(desk, code):
    b, now = desk
    b.quotes.fetch.side_effect = SpyCloseDataError(code)
    b.schedule(bars(), now[0], END, {})
    await b._update
    _, card, image = board.spy_close_delivery.upsert.await_args.args
    assert "超短方向" in card.description and "暂停 GEX 和收盘估计" in card.description
    assert image is None
    assert board.spy_close_delivery.upsert.await_args.kwargs["paused_at"] == now[0]
    latest = (await read_saved(b))["latest"]
    assert latest["direction_5m"]["reference"] == bars()[-1].close
    assert not set(latest).intersection({"center", "net_gex", "centers", "volumes"})
    now[0] += 5 * MIN
    b.quotes.fetch.side_effect = SpyCloseDataError("SPY_SPOT_STALE_OR_INVALID")
    b.schedule(bars(35), now[0], END, await read_saved(b))
    await b._update
    _, paused, image = board.spy_close_delivery.upsert.await_args.args
    assert "超短方向" not in paused.description and image is None
    assert "direction_5m" not in (await read_saved(b))["latest"]


@pytest.mark.asyncio
async def test_direction_failure_keeps_original_card_and_image(desk, monkeypatch):
    b, now = desk
    monkeypatch.setattr(board, "forecast", MagicMock(side_effect=ValueError))
    b.schedule(bars(), now[0], END, {})
    await b._update
    _, card, image = board.spy_close_delivery.upsert.await_args.args
    assert "超短方向" not in card.description and "预估收盘" in card.description
    assert image.startswith(b"\x89PNG")
    assert "direction_5m" not in (await read_saved(b))["latest"]


@pytest.mark.asyncio
async def test_no_cross_cycle_send_and_no_open_data_call_on_denied_channel(desk, monkeypatch):
    b, now = desk

    def delayed(*_):
        now[0] += 5 * MIN
        return snapshot(bars())

    b.quotes.fetch.side_effect = delayed
    b.schedule(bars(), now[0], END, {})
    await b._update
    monkeypatch.setattr(b, "_channel", MagicMock(side_effect=PermissionError))
    b.schedule(bars(35), now[0], END, {})
    await b._update
    b.quotes.fetch.assert_awaited_once()
    board.spy_close_delivery.upsert.assert_not_called()


@pytest.mark.asyncio
async def test_bumps_only_for_other_messages_in_this_market_channel(desk, monkeypatch):
    b, now = desk
    b.schedule(bars(), now[0], END, {})
    await b._update
    card = board.spy_close_delivery.upsert.await_args.args[1]
    msg = SimpleNamespace(
        guild=SimpleNamespace(id=1),
        channel=SimpleNamespace(id=7),
        webhook_id=None,
        author=SimpleNamespace(id=21),
        embeds=[card],
    )
    b.on_message(msg)
    msg.embeds = [discord.Embed(title="Other")]
    msg.channel.id = 8
    b.on_message(msg)
    assert b._move is None
    monkeypatch.setattr(
        board,
        "asyncio",
        SimpleNamespace(sleep=AsyncMock(), create_task=asyncio.create_task, gather=asyncio.gather),
    )
    msg.channel.id = 7
    for _ in range(4):
        b.on_message(msg)
    await b._move
    board.spy_close_delivery.bump.assert_awaited_once()
    saved = await read_saved(b)
    assert saved["message_id"] == 52 and len(saved["history"]) == 1
    b.quotes.fetch.assert_awaited_once()


def test_frozen_batch_uses_options_only_on_adjacent_matching_strikes():
    from app.services.spy_close_models import MODELS, forecasts

    rows = bars()
    snap = snapshot(rows)
    points = list(snap.by_strike)
    snap = replace(
        snap,
        gamma_magnet=101,
        by_strike=tuple([replace(points[0], strike=98), *points, replace(points[-1], strike=102)]),
    )
    volumes = {str(k): [100, 100] for k in range(98, 103)}
    before = {
        "asof": (rows[-1].ts - 5 * MIN).isoformat(),
        "magnet": 100,
        "volumes": {str(k): [80, 80] for k in range(98, 103)},
    }
    batch = forecasts(rows, snap, END, 96, volumes, before)
    assert set(batch.estimates) == set(MODELS)
    assert batch.estimates["original"] == estimate(rows, snap, END)
    assert batch.inputs["magnet_shift"] == 1 and batch.inputs["atm_share"] == 0.6
    assert batch.inputs["gap"] > 0
    assert batch.inputs["vwap"] < snap.spot
    assert len({result.center for result in batch.estimates.values()}) > 3
    volumes["100"] = [0, 0]
    assert forecasts(rows, snap, END, 96, volumes, before).inputs["atm_share"] is None
    before["asof"] = (rows[-1].ts - 10 * MIN).isoformat()
    stale = forecasts(rows, snap, END, None, volumes, before)
    assert all(stale.inputs[k] is None for k in ("magnet_shift", "atm_share", "gap"))


@pytest.mark.asyncio
async def test_freeze_model_and_store_all_comparisons_without_multiple_sends(desk):
    from app.services.spy_close_models import MODELS, VERSION

    b, now = desk
    b.quotes.volumes.return_value = {"100": [124, 126]}
    choice = {"version": VERSION, "model": "revert", "source": "live"}
    b.schedule(bars(), now[0], END, {"choice": choice}, 96)
    await b._update
    saved = await read_saved(b)
    assert saved["choice"] == choice
    assert saved["latest"]["model"] == "revert"
    assert saved["latest"]["center"] == saved["latest"]["centers"]["revert"]
    assert set(saved["history"]["10:00"]["centers"]) == set(MODELS)
    assert not saved["history"]["10:00"].get("volumes")
    assert saved["latest"]["volumes"] == {"100": [124, 126]}
    board.spy_close_delivery.upsert.assert_awaited_once()
    b.quotes.fetch.assert_awaited_once()
