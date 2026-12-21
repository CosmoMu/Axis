"""SPY end-of-session channel routing with synthetic quotes and a real session store."""

from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from app.bot.cogs import flow
from app.bot.flow_delivery import TRACKER, _same_lotto, deliver
from app.bot.flow_lotto_card import lotto_card, publish_lotto
from app.db.models import FlowSession, GuildConfig
from app.db.session import Database
from app.integrations.flow_quotes import OptionQuote, PollQuotes
from app.services.flow_lotto import CONFIRM_KEY, KEY, MIN, advance_lotto, finish_lotto, needs_poll
from app.services.flow_strategy import Bar
from app.services.trading_calendar import ET, TradingCalendarService

CLOSE = datetime(2026, 12, 16, 16, 0, tzinfo=ET)
START = (CLOSE - 15 * MIN).replace(second=8)
EARLY = datetime(2026, 11, 27, 13, 0, tzinfo=ET)
pytestmark = pytest.mark.asyncio


def bars(n=0, *, first=1, sign=1, close=CLOSE):
    end = close - 15 * MIN
    at = close.replace(hour=9, minute=31)
    rows = []
    while at <= end + n * MIN:
        delta = (at - end) // MIN
        spot = 700 + sign * (
            -0.25 if delta < -5 else 0 if delta < 0 else 0.2 if delta < first else 0.6
        )
        rows.append(Bar(at, spot, spot + 0.4, spot - 0.4, spot, 1200 if delta >= first else 1000))
        at += MIN
    return {"SPY": rows}


def book(t=START, *, bid=0.49, sign=1):
    side, strike = ("CALL", 701) if sign == 1 else ("PUT", 699)
    code = f"US.SPY{t:%y%m%d}{side[0]}{strike}000"
    return OptionQuote(
        code,
        bid,
        round(bid + 0.01, 2),
        t,
        "SPY",
        t.date(),
        strike,
        side,
        delta=sign * 0.45,
        theta=-1.5,
        bid_size=2,
        ask_size=2,
        received_at=t,
    )


def feed(q):
    source = AsyncMock()
    source.lotto_quotes.return_value = {q.code: q} if q else {}
    return PollQuotes(source)


def session():
    return {"trend": {"delivery": "channels", "trades": []}, "trades": [], "receipts": {}}


@pytest.mark.parametrize("close,sign", [(CLOSE, 1), (EARLY, -1)])
@pytest.mark.parametrize("multi_only", [True, False])
async def test_new_confirmation_through_restarts_price_change_and_trailing_stop(
    monkeypatch, close, sign, multi_only
):
    assert TradingCalendarService().session_close(close.date()).astimezone(ET) == close
    db = Database("sqlite+aiosqlite:///:memory:")
    async with db.engine.begin() as conn:
        await conn.run_sync(GuildConfig.__table__.create)
        await conn.run_sync(FlowSession.__table__.create)
    bot = MagicMock()
    bot.get_guild.return_value = SimpleNamespace(id=1)
    source = AsyncMock()
    posts = []

    async def send(channel, card, existing=None, **options):
        if (card.title or "").startswith("SPY LOTTO"):
            posts.append((channel, card, existing, options.get("silent", False)))
            return SimpleNamespace(id=existing or 887 + len(posts))
        return SimpleNamespace(id=999)

    monkeypatch.setattr(flow, "private_room", lambda g, ids, key: key)
    monkeypatch.setattr(flow, "deliver", send)

    async def tick(n, bid, enabled=True):
        q = book((close - (15 - n) * MIN).replace(second=8), bid=bid, sign=sign)
        source.bars.return_value = bars(n, sign=sign, close=close)
        source.lotto_quotes.return_value = {q.code: q}
        cog = flow.FlowCog(
            bot,
            db,
            {"guild_id": 1},
            source,
            trend_enabled=True,
            etf_enabled=enabled,
            multi_only=multi_only,
        )
        await cog.tick(q.timestamp)
        async with db.session() as sess:
            return (await sess.get(FlowSession, (1, close.date()))).payload

    try:
        assert KEY not in await tick(-1, 0.49)
        assert KEY not in await tick(0, 0.49, False)
        assert posts == []
        state = await tick(0, 0.49)
        assert state[KEY]["phase"] == "watch"
        if multi_only:
            assert state[KEY]["shadow"]
            await tick(0, 0.49)
            active = await tick(1, 0.59)
            assert active[KEY]["entry"] == 0.60 and needs_poll(active)
            assert (await tick(2, 0.73))[KEY]["tp1"]
            closed = await tick(3, 0.55)
            assert closed[KEY]["phase"] == "closed" and closed[KEY]["bid"] == 0.55
            assert not needs_poll(closed) and not posts
            assert KEY not in closed["receipts"] and CONFIRM_KEY not in closed["receipts"]
            source.spxw_reference.assert_not_called()
            return
        assert state["receipts"][KEY] == 888
        assert "待确认" in posts[0][1].title
        await tick(0, 0.49)
        assert len(posts) == 1
        state = await tick(1, 0.59)
        assert state["receipts"][KEY] == 888
        assert state["receipts"][CONFIRM_KEY] == 889
        assert state["receipts"][KEY + "_slot"] == "watch"
        assert state[KEY]["entry"] == 0.60
        assert state[KEY]["sl"] == 0.42
        assert state[KEY]["plan"]["qty"] == 1 and not state[KEY]["plan"]["can_add"]
        assert needs_poll(state) and "跟踪中" in posts[-1][1].title
        assert source.lotto_quotes.await_args.args[0] == [state[KEY]["code"]]
        state = await tick(2, 0.73)
        assert state[KEY]["tp1"] and state[KEY]["sl"] >= 0.60
        state = await tick(3, 0.55)
        assert state[KEY]["phase"] == "closed" and "移动 SL" in state[KEY]["reason"]
        assert not needs_poll(state)
        assert not state["trades"] and not state["trend"]["trades"]
        await tick(4, 1.25)
        assert len(posts) == 4
        assert [p[2] for p in posts] == [None, None, 889, 889]
        assert [p[3] for p in posts] == [False, False, True, True]
        assert "突破确认" in posts[1][1].title
        assert {p[0] for p in posts} == {TRACKER}
        assert not _same_lotto(posts[0][1], posts[1][1])
        assert _same_lotto(posts[1][1], posts[-1][1])
        assert source.lotto_quotes.await_count == 4
        source.quotes.assert_not_called()
    finally:
        await db.engine.dispose()


@pytest.mark.parametrize(
    "change",
    [
        {"ask": 1.01, "bid": 1.00},
        {"bid": 0.45},
        {"bid_size": 0},
        {"theta": None},
        {"delta": 0.19},
        {"delta": -0.4},
        {"timestamp": START - timedelta(seconds=17)},
        {"ask": 0.2, "bid": 0.19},
    ],
)
async def test_no_forced_trade(change):
    state = session()
    await advance_lotto(state, bars(), feed(replace(book(), **change)), START, CLOSE)
    assert state[KEY]["phase"] == "skip" and "entry" not in state[KEY]


async def test_cannot_switch_strike_at_confirmation_or_start_late():
    state = session()
    await advance_lotto(state, bars(1), feed(book(START + MIN)), START + MIN, CLOSE)
    assert KEY not in state
    await advance_lotto(state, bars(), feed(book()), START, CLOSE)
    state["receipts"][KEY] = 123
    changed = replace(book(START + MIN), strike=702, code="US.SPY261216C702000")
    await advance_lotto(state, bars(1), feed(changed), START + MIN, CLOSE)
    assert state[KEY]["phase"] == "skip" and "entry" not in state[KEY]


async def test_no_data_and_late_delivery_do_not_start_tracking():
    state = session()
    await advance_lotto(state, {}, feed(None), START, CLOSE)
    assert KEY not in state
    await advance_lotto(state, {}, feed(None), START.replace(second=22), CLOSE)
    assert "行情" in state[KEY]["reason"]
    state = session()
    await advance_lotto(state, bars(first=0), feed(book()), START, CLOSE)
    assert state[KEY]["phase"] == "active"
    sender = AsyncMock()
    await publish_lotto(state, sender, START.replace(second=26))
    assert state[KEY]["phase"] == "skip" and "过期" in sender.await_args.args[2].description
    sender.reset_mock()
    await publish_lotto(state, sender, START + MIN)
    sender.assert_not_called()


@pytest.mark.parametrize("open_trade", [True, False])
async def test_respects_existing_spy_limits(open_trade):
    state = session()
    for i in range(1 if open_trade else 2):
        t = START - (100 - i * 30) * MIN
        trade = dict(symbol="SPY", entry_at=t.isoformat(), signal={"direction": "PUT"})
        if not open_trade:
            trade.update(exit_at=(t + MIN).isoformat(), entry=1.0, exit=0.6)
        state["trend"]["trades"].append(trade)
    source = feed(book())
    await advance_lotto(state, bars(), source, START, CLOSE)
    assert "风控" in state[KEY]["reason"]
    source.source.lotto_quotes.assert_not_called()


@pytest.mark.parametrize(
    "last_bid,reason", [(0.35, "触及 SL"), (0.70, "+40%"), (0.48, "收盘前"), (None, "收盘前")]
)
async def test_end_uses_fresh_bid_only(last_bid, reason):
    state = session()
    await advance_lotto(state, bars(first=0), feed(book()), START, CLOSE)
    state["receipts"][KEY] = 123
    await advance_lotto(state, {}, feed(None), START + MIN, CLOSE)
    assert state[KEY]["bid"] is None
    t = (CLOSE - 2 * MIN).replace(second=25)
    await advance_lotto(state, {}, feed(book(t, bid=last_bid) if last_bid else None), t, CLOSE)
    item = state[KEY]
    assert item["phase"] == "closed" and reason in item["reason"] and item["bid"] == last_bid
    if not last_bid:
        assert "不计报价涨跌" in lotto_card(item).description


async def test_expiry_deletion_and_missing_session():
    state = session()
    await advance_lotto(state, bars(), feed(book()), START, CLOSE)
    state["receipts"][KEY] = 123
    for n in range(1, 10):
        await advance_lotto(state, bars(n, first=12), feed(None), START + n * MIN, CLOSE)
    assert state[KEY]["phase"] == "skip" and "截止" in state[KEY]["reason"]
    state = session()
    await advance_lotto(state, bars(first=0), feed(book()), START, CLOSE)
    state["receipts"][KEY] = "deleted"
    sender = AsyncMock()
    await publish_lotto(state, sender, START)
    sender.assert_not_called()
    finish_lotto(state)
    assert state[KEY]["phase"] == "closed" and state[KEY]["bid"] is None


async def test_lost_receipt_and_expired_entry_reuse_only_own_card_today():
    state = session()
    await advance_lotto(state, bars(), feed(book()), START, CLOSE)
    item = state[KEY]
    original = lotto_card(item)
    other = lotto_card(item | {"start": (START - timedelta(days=1)).isoformat()})
    final = lotto_card(item | {"phase": "skip", "reason": "过期"})
    channel = MagicMock(spec=discord.TextChannel)
    channel.guild.me.id = 42

    async def history(limit):
        yield SimpleNamespace(author=channel.guild.me, embeds=[other], id=1)
        yield SimpleNamespace(author=SimpleNamespace(id=41), embeds=[original], id=2)
        yield SimpleNamespace(author=channel.guild.me, embeds=[original], id=3)

    channel.history = history
    msg = channel.get_partial_message.return_value
    msg.edit = AsyncMock(return_value=SimpleNamespace(id=3))
    assert (await deliver(channel, final)).id == 3
    channel.get_partial_message.assert_called_once_with(3)
    msg.edit.assert_awaited_once_with(embed=final)
    channel.send.assert_not_awaited()


async def test_unacknowledged_transition_does_not_generate_an_exit():
    state = session()
    await advance_lotto(state, bars(), feed(book()), START, CLOSE)
    state["receipts"] = {KEY: 123, KEY + "_slot": "watch"}
    await advance_lotto(state, bars(1), feed(book(START + MIN)), START + MIN, CLOSE)
    assert state[KEY]["phase"] == "active"
    await advance_lotto(state, {}, feed(book(START + 2 * MIN, bid=1.45)), START + 2 * MIN, CLOSE)
    send = AsyncMock()
    await publish_lotto(state, send, START + 2 * MIN)
    assert state[KEY]["phase"] == "skip" and "过期" in send.await_args.args[2].description


async def test_intraminute_volume_and_direction_gates():
    state = session()
    weak = bars(first=0)
    weak["SPY"][-1] = replace(weak["SPY"][-1], volume=995)
    await advance_lotto(state, weak, feed(book()), START, CLOSE)
    assert state[KEY]["phase"] == "watch"
    state["receipts"][KEY] = 123
    await advance_lotto(
        state, bars(1, sign=-1), feed(book(START + MIN, sign=-1)), START + MIN, CLOSE
    )
    assert state[KEY]["phase"] == "watch" and state[KEY]["side"] == "CALL"
    await advance_lotto(state, bars(3), feed(book(START + 3 * MIN)), START + 3 * MIN, CLOSE)
    assert state[KEY]["phase"] == "skip" and "中断" in state[KEY]["reason"]


async def _confirmed_after_watch():
    state = session()
    await advance_lotto(state, bars(), feed(book()), START, CLOSE)
    original = lotto_card(state[KEY])
    state["receipts"] = {KEY: 101, KEY + "_slot": "watch"}
    await advance_lotto(state, bars(1), feed(book(START + MIN)), START + MIN, CLOSE)
    return state, original


async def test_discord_history_does_not_swallow_breakout_or_resend_after_lost_commit():
    state, watch = await _confirmed_after_watch()
    card = lotto_card(state[KEY])
    channel = MagicMock(spec=discord.TextChannel)
    channel.guild.me.id = 42
    messages = [SimpleNamespace(id=101, author=channel.guild.me, embeds=[watch])]

    async def history(limit):
        for msg in messages:
            yield msg

    channel.history = history
    new = SimpleNamespace(id=202, author=channel.guild.me, embeds=[card])
    channel.send.return_value = new
    assert (await deliver(channel, card)).id == 202
    channel.send.assert_awaited_once()
    assert not channel.send.await_args.kwargs.get("silent")
    messages.insert(0, new)
    assert (await deliver(channel, card)).id == 202
    channel.send.assert_awaited_once()
    channel.get_partial_message.assert_not_called()


async def test_stale_retry_can_only_recover_the_confirmation():
    state, watch = await _confirmed_after_watch()
    card = lotto_card(state[KEY])

    async def recover(lookup):
        assert not _same_lotto(lookup, watch)
        assert _same_lotto(card, lookup)
        return SimpleNamespace(id=202)

    send = AsyncMock()
    await publish_lotto(state, send, START + 2 * MIN, recover=recover)
    assert state["receipts"][CONFIRM_KEY] == 202
    assert state["receipts"][KEY] == 101
    assert send.await_args.args[1] == CONFIRM_KEY and send.await_args.kwargs["silent"]
    assert state[KEY]["phase"] == "active"


async def test_immediate_confirmation_and_existing_single_card_remain_single():
    state = session()
    await advance_lotto(state, bars(first=0), feed(book()), START, CLOSE)
    send = AsyncMock()
    await publish_lotto(state, send, START)
    assert send.await_args.args[1] == KEY and not send.await_args.kwargs["silent"]
    state["receipts"] = {KEY: 101, KEY + "_slot": send.await_args.kwargs["slot"]}
    await publish_lotto(state, send, START)
    send.assert_awaited_once()
    await advance_lotto(state, {}, feed(book(START + MIN, bid=0.81)), START + MIN, CLOSE)
    await publish_lotto(state, send, START + MIN)
    assert state[KEY]["phase"] == "closed"
    assert send.await_count == 2 and send.await_args.args[1] == KEY
    assert send.await_args.kwargs["silent"]


async def test_deleted_confirmation_never_falls_back_to_observation():
    state, _ = await _confirmed_after_watch()
    state["receipts"][CONFIRM_KEY] = "deleted"
    assert not needs_poll(state)
    send = AsyncMock()
    provider = feed(book(START + 2 * MIN))
    await advance_lotto(state, {}, provider, START + 2 * MIN, CLOSE)
    provider.source.lotto_quotes.assert_not_called()
    await publish_lotto(state, send, START + 2 * MIN)
    finish_lotto(state)
    await publish_lotto(state, send, CLOSE)
    send.assert_not_awaited()


async def test_unconfirmed_deadline_only_edits_observation():
    state = session()
    await advance_lotto(state, bars(), feed(book()), START, CLOSE)
    state["receipts"] = {KEY: 101, KEY + "_slot": "watch"}
    await advance_lotto(state, {}, feed(None), START + 10 * MIN, CLOSE)
    send = AsyncMock()
    await publish_lotto(state, send, START + 10 * MIN)
    assert send.await_args.args[1] == KEY and send.await_args.kwargs["silent"]
    assert "观望" in send.await_args.args[2].title


async def test_final_edit_retried_even_when_daily_reports_delivered():
    state, _ = await _confirmed_after_watch()
    state["receipts"].update({CONFIRM_KEY: 202, CONFIRM_KEY + "_slot": "active:1", "daily": 303})
    state["trend"]["receipts"] = {"daily": 404}
    finish_lotto(state)
    cog = flow.FlowCog(
        MagicMock(), MagicMock(), {}, AsyncMock(), trend_enabled=True, etf_enabled=True
    )
    assert cog._needs_close(state)
    send = AsyncMock()
    await publish_lotto(state, send, CLOSE)
    assert send.await_args.args[1] == CONFIRM_KEY and send.await_args.kwargs["silent"]
    state["receipts"][CONFIRM_KEY + "_slot"] = "closed"
    assert not cog._needs_close(state)
