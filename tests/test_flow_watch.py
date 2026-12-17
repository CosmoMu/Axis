"""Observe underlying prices without creating simulated or real trades."""

from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from app.bot.cogs import flow
from app.bot.flow_cards import EQUITIES, watch_card
from app.bot.flow_delivery import deliver
from app.db.models import FlowSession, GuildConfig
from app.db.session import Database
from app.integrations.flow_quotes import SYMBOLS
from app.services.flow_strategy import Bar
from app.services.flow_watch import (
    choose,
    observe_watch,
    unpack,
    watch_candidates,
    watch_marker,
    watch_outcome,
)
from app.services.trading_calendar import ET

MIN = timedelta(minutes=1)
TRIGGER = datetime(2026, 12, 14, 9, 36, tzinfo=ET)


def sample():
    prefix = [Bar(TRIGGER - i * MIN, 100, 100.25, 99.75, 100, 1000) for i in range(5, 0, -1)]
    return [*prefix, Bar(TRIGGER, 100, 100.8, 99.95, 100.7, 1500)]


def minutes(extra=0):
    return sample() + [
        Bar(TRIGGER + i * MIN, 100, 101, 99, 100.1 if i in (1, 6) else 100.55, 900)
        for i in range(1, extra + 1)
    ]


def fresh():
    return observe_watch({}, {"SPY": sample()}, TRIGGER, ["SPY"])


def test_separate_morning_midday_late_budgets():
    e = next(watch_candidates("SPY", sample()))
    h = []
    for start, n in (((9, 36), 5), ((11, 31), 3), ((13, 30), 4)):
        for i in range(n + 1):
            event = replace(
                e,
                symbol=f"T{len(h)}",
                ts=TRIGGER.replace(hour=start[0], minute=start[1]) + i * 5 * MIN,
            )
            assert choose([event], h) == ([event] if i < n else [])
            if i < n:
                h.append(event)
    assert len(h) == 12


def test_data_gaps_retry_and_only_original_five_closes():
    series = sample()
    early = observe_watch({}, {}, TRIGGER, ["SPY"])
    assert early == {"events": []}
    for bad in (
        series[1:],
        series[:-1],
        series + [series[-1]],
        minutes(1),
        [*series[:-1], replace(series[-1], low=-1)],
    ):
        assert not observe_watch({}, {"SPY": bad}, TRIGGER, ["SPY"])["events"]
    assert not observe_watch({}, {"SPY": series}, TRIGGER.replace(second=26), ["SPY"])["events"]
    state = {"watch": early}
    state["watch"] = observe_watch(state, {"SPY": series}, TRIGGER.replace(second=12), ["SPY"])
    assert state["watch"] == fresh()
    missing = observe_watch(state, {}, TRIGGER + 5 * MIN, ["SPY"])
    assert not missing["events"][0].get("gap")
    missing = observe_watch(state, {}, TRIGGER.replace(second=20) + 5 * MIN, ["SPY"])
    assert missing["events"][0]["gap"] and missing["events"][0]["last"] is None
    assert observe_watch({**state, "finished": True}, {}, TRIGGER + timedelta(days=1), ["SPY"])[
        "events"
    ][0]["gap"]
    final = observe_watch(state, {"SPY": minutes(6)}, TRIGGER + 6 * MIN, ["SPY"])
    item = final["events"][0]
    assert item["last"] == 100.55 and item["slot"] == 5 and item["retest"]
    assert "再次站上" in watch_card(item, unpack(item), None).description
    assert state["watch"] == fresh()
    assert (
        observe_watch({"trades": [{"symbol": "SPY"}]}, {"SPY": series}, TRIGGER, ["SPY"])["events"]
        == []
    )


@pytest.mark.asyncio
async def test_silent_dispatch_and_no_mentions():
    item = fresh()["events"][0]
    card = watch_card(item, unpack(item), None)
    channel = MagicMock(spec=discord.TextChannel)
    channel.send = AsyncMock()
    await deliver(channel, card, silent=True)
    assert channel.send.await_args.kwargs["silent"]
    mentions = channel.send.await_args.kwargs["allowed_mentions"]
    assert mentions.to_dict() == discord.AllowedMentions.none().to_dict()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["ok", "deleted", "missed", "slow"])
async def test_private_watch_one_message_no_execution_on_restart(monkeypatch, case):
    db = Database("sqlite+aiosqlite:///:memory:")
    async with db.engine.begin() as conn:
        await conn.run_sync(GuildConfig.__table__.create)
        await conn.run_sync(FlowSession.__table__.create)
    bot = MagicMock()
    bot.get_guild.return_value = SimpleNamespace(id=1)
    feed = AsyncMock()
    ids = {"guild_id": 1, "channels": {"flow_radar": 23}}
    watch = []
    posts = []

    async def publish(channel, card, image, existing, silent=False):
        if silent:
            assert channel == "flow_radar" and image is None and "非入场" in card.description
            watch.append((existing, card))
            if case == "deleted" and existing:
                raise discord.NotFound(SimpleNamespace(status=404, reason="gone"), "gone")
            if case == "missed":
                raise RuntimeError("no connection")
            return SimpleNamespace(id=88)
        posts.append((channel, card))
        return SimpleNamespace(id=existing or len(posts))

    monkeypatch.setattr(flow, "private_room", lambda guild, ids, key: key)
    monkeypatch.setattr(flow, "deliver", publish)
    if case == "slow":
        ticks = iter([0, 61])
        monkeypatch.setattr(flow, "monotonic", lambda: next(ticks, 61))

    async def tick(i):
        feed.bars.return_value = {s: minutes(i) for s in SYMBOLS}
        cog = flow.FlowCog(bot, db, ids, feed)
        await cog.tick(TRIGGER.replace(second=8) + i * MIN)

    try:
        if case == "missed":
            with pytest.raises(RuntimeError, match="Incomplete"):
                await tick(0)
        else:
            await tick(0)
            await tick(0)
        for i in range(1, 7):
            await tick(i)
        await flow.FlowCog(bot, db, ids, feed).tick(TRIGGER.replace(hour=16))
        async with db.session() as session:
            data = (await session.get(FlowSession, (1, TRIGGER.date()))).payload
        assert not data["trades"]
        assert len(data["watch"]["events"]) == 1
        event = unpack(data["watch"]["events"][0])
        assert event.symbol in EQUITIES
        marker = watch_marker(event)
        if case == "ok":
            assert [mid for mid, _ in watch] == [None, 88, 88, 88, 88, 88]
            assert "5 分钟后" in watch[-1][1].description and "观察结束" in watch[-1][1].description
            assert "观察中 2/5" in watch[2][1].description
            assert "形成中" in watch[0][1].fields[0].value
            assert "channels/1/23/" in watch[0][1].fields[-1].value
            assert data["receipts"][marker] == 88
        elif case == "deleted":
            assert len(watch) == 2 and data["receipts"][marker] == "deleted"
        else:
            assert len(watch) == int(case == "missed") and marker not in data["receipts"]
        assert posts[-1][0] == "flow_futures" and "已计 0 笔" in posts[-1][1].description
        assert {room for room, _ in posts} <= {"flow_futures", "flow_radar", "flow_market"}
        feed.select.assert_not_awaited()
        feed.quotes.assert_not_awaited()
    finally:
        await db.dispose()


@pytest.mark.parametrize(
    "side,price,retest,expected",
    [
        ("CALL", 100.4, False, "仍在上方"),
        ("PUT", 99.5, False, "仍在下方"),
        ("CALL", 99.5, True, "已跌回下方"),
        ("PUT", 100.5, True, "已涨回上方"),
        ("CALL", 100.4, True, "再次站上"),
        ("PUT", 99.5, True, "再次跌破"),
        ("PUT", 100, True, "回到突破价"),
        ("CALL", None, False, "行情不完整"),
    ],
)
def test_watch_leads_with_what_happened_then_shows_trigger_details(side, price, retest, expected):
    event = replace(
        unpack(fresh()["events"][0]),
        symbol="AMD",
        side=side,
        level=100,
        price=100.6 if side == "CALL" else 99.4,
    )
    item = dict(slot=5, last=price, penultimate=price, retest=retest, gap=price is None)
    card = watch_card(item, event, None)
    direction = "向上突破" if side == "CALL" else "向下跌破"
    assert card.title == f"AMD · {direction} $100.00 · {watch_outcome(item, event)}"
    assert expected in card.description.splitlines()[0]
    if price is None:
        assert "$" not in card.description
    else:
        assert f"5 分钟后 **${price:.2f}**" in card.description
    assert "09:41" in card.description and "09:36" in card.fields[0].name
    assert "成交量" not in card.description and "成交量" in card.fields[0].value
    assert "15 分钟形成中" in card.fields[0].value
    assert "不计战绩" in card.footer.text


def test_watch_does_not_round_a_small_break_to_a_tie():
    item = fresh()["events"][0]
    event = replace(unpack(item), price=100.251)
    card = watch_card({**item, "last": event.price}, event, None)
    assert "$100.25" in card.title and "$100.251" in card.description
    assert "等待下一分钟收盘" in card.description


@pytest.mark.parametrize(
    ("side", "fourth", "fifth", "outcome"),
    [
        ("CALL", 100.4, 100.3, "已确认"),
        ("CALL", 100.25, 100.4, "回落"),
        ("CALL", 100.4, 100.25, "回落"),
        ("CALL", 100.4, 100.19, "失效"),
        ("PUT", 100.2, 100.1, "已确认"),
        ("PUT", 100.25, 100.15, "回落"),
        ("PUT", 100.1, 100.25, "回落"),
        ("PUT", 100.1, 100.26, "失效"),
    ],
)
def test_final_watch_requires_two_consecutive_one_minute_closes(side, fourth, fifth, outcome):
    item = fresh()["events"][0]
    event = replace(unpack(item), symbol="AMD", side=side)
    pending = dict(item, slot=4, last=fourth)
    assert watch_outcome(pending, event) == "待确认"
    card = watch_card(pending, event, None)
    assert "待确认" in card.title and "非入场" in card.description
    assert "09:40 和 09:41" in card.fields[1].name and "1 分钟" in card.fields[1].name
    assert "确认" in card.fields[1].value and "失效" in card.fields[1].value
    final = dict(item, slot=5, last=fifth, penultimate=fourth)
    assert watch_outcome(final, event) == outcome
    result = watch_card(final, event, None)
    assert result.title.endswith(outcome) and "非入场信号" in result.description
    assert f"${fourth:.2f} → ${fifth:.2f}" in result.fields[1].value
    assert watch_outcome(dict(final, gap=True), event) == "数据不足"
    assert watch_outcome(dict(item, slot=5), event) == "数据不足"


@pytest.mark.parametrize("family", ["first", "trend"])
def test_active_channel_trade_blocks_new_watch_but_not_a_final_update(family):
    trade = {"symbol": "NVDA"}
    book = {"trades": [trade], "receipts": {"entry0": 12}}
    state = book if family == "first" else {"trend": {**book, "delivery": "channels"}}
    ticks = {"NVDA": sample()}
    assert not observe_watch(state, ticks, TRIGGER, ["NVDA"])["events"]
    for exception in ({"missed_entry": True}, {"opening_shadow": True}, {"reason": "TIME"}):
        trade.update(exception)
        assert observe_watch(state, ticks, TRIGGER, ["NVDA"])["events"]
        trade.pop(next(iter(exception)))

    # The active signal appeared after a watch was sent. Its five-minute update is still owed.
    state["watch"] = observe_watch({}, ticks, TRIGGER, ["NVDA"])
    data = minutes(6)
    data[-3] = replace(data[-3], close=100.15)
    result = observe_watch(state, {"NVDA": data}, TRIGGER + 6 * MIN, ["NVDA"])
    event = unpack(result["events"][0])
    assert len(result["events"]) == 1
    item = result["events"][0]
    assert (item["penultimate"], item["last"]) == (100.15, 100.55)
    assert watch_outcome(item, event) == "回落"


def test_production_universe_never_competes_with_etfs():
    assert EQUITIES == (
        "NVDA",
        "AMD",
        "TSLA",
        "AAPL",
        "MSFT",
        "MU",
        "META",
        "GOOGL",
        "SNDK",
        "SPCX",
    )
    data = {s: sample() for s in SYMBOLS}
    for s in ("SPY", "QQQ", "GLD"):
        data[s][-1] = replace(data[s][-1], volume=9000)
    result = observe_watch({}, data, TRIGGER, EQUITIES)
    assert [unpack(item).symbol for item in result["events"]] == ["AAPL"]


def test_one_missing_name_cannot_hide_a_valid_radar_event_until_after_cutoff():
    bars = {"SPY": sample()}
    assert not observe_watch({}, bars, TRIGGER.replace(second=10), ["SPY", "BE"])["events"]
    late = observe_watch({}, bars, TRIGGER.replace(second=18), ["SPY", "BE"])
    assert late["events"] == fresh()["events"]
