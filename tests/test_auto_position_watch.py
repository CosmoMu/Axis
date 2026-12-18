"""End-to-end private mirror ticks without a broker or Discord connection."""

import json
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.bot import position_watch as watch
from app.bot.moomoo_activity_cards import RED
from app.integrations.moomoo_activity import (
    ActivityAccount,
    ActivityFill,
    ActivityPosition,
    ActivitySnapshot,
)
from app.integrations.position_quotes import PositionQuote
from app.services.flow_strategy import Bar
from app.services.trading_calendar import ET, TradingCalendarService

START = datetime(2027, 1, 11, 10, 0, 5, tzinfo=ET)
CALL = "US.ABC270115C50000"
PUT = "US.ABC270115P50000"
STOCK = "US.ABC"
COMBO = "US.ABC270115C49/50/51"
ACCOUNT = "masked-only"


def position(code=CALL, qty="2", cost="1.85", **kw):
    return ActivityPosition(
        ACCOUNT, code, D(qty), D(cost) if cost else None, D("2.50"), D(10), **kw
    )


def fill(key, side, qty, sec=0):
    return ActivityFill(
        ACCOUNT, key, None, CALL, side, D(qty), D(2), START + timedelta(seconds=sec)
    )


@pytest.fixture
def run(tmp_path, monkeypatch):
    path = tmp_path / "watch.json"
    ids = {"guild_id": 1, "channels": {"one_k_challenge": 3}}
    watch._save(
        path, dict(mode="auto", guild_id=1, channel_id=3, account_ref=ACCOUNT, positions={})
    )
    room = Mock()
    bot = Mock()
    bot.user.id = 4
    ctx = SimpleNamespace(
        path=path, messages=[], room=room, now=START, bot=bot, close=50, bid="1.50", bad=set()
    )

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return ctx.now.astimezone(tz)

    monkeypatch.setattr(watch, "datetime", Clock)

    async def send(embed, allowed_mentions):
        assert not allowed_mentions.everyone and not allowed_mentions.roles
        assert ACCOUNT not in str(embed.to_dict())
        msg = SimpleNamespace(
            id=len(ctx.messages) + 1,
            author=bot.user,
            embeds=[embed],
            created_at=ctx.now,
            edit=AsyncMock(),
        )
        ctx.messages.append(msg)
        return msg

    async def history(limit):
        for m in reversed(ctx.messages[-limit:]):
            yield m

    room.history = history
    room.send = AsyncMock(side_effect=send)
    room.fetch_message = AsyncMock(side_effect=lambda idx: ctx.messages[idx - 1])
    ctx.private = Mock(return_value=room)
    monkeypatch.setattr(watch, "private_channel", ctx.private)

    def quotes(host, port, codes, wanted, end):
        bars = tuple(
            Bar(
                end - timedelta(minutes=i),
                50,
                max(51, ctx.close),
                min(49, ctx.close),
                ctx.close,
                100,
            )
            for i in range(4, -1, -1)
        )
        return {
            code: PositionQuote(
                D(50) if code not in ctx.bad else None,
                D(ctx.bid) if ctx.bid else None,
                bars if code in wanted and code not in ctx.bad else (),
            )
            for code in codes
        }

    ctx.quotes = Mock(side_effect=quotes)
    monkeypatch.setattr(watch, "read_positions", ctx.quotes)
    cal = TradingCalendarService()

    async def tick(*positions, sec=0, fills=(), age=0, acct=ACCOUNT):
        ctx.now = START + timedelta(seconds=sec)
        snap = ActivitySnapshot(
            (ActivityAccount(acct, None, None, None),),
            positions,
            (),
            fills,
            ctx.now - timedelta(seconds=age),
        )
        await watch.PositionWatch(path, ids, "test", 1).tick(bot, snap, cal, ctx.now)
        return json.loads(path.read_text()).get("positions", {})

    ctx.tick = tick
    return ctx


@pytest.mark.asyncio
async def test_multiple_positions_restart_auto_flat_reopen(run):
    a, b = position(), position(PUT)
    assert await run.tick() == {}
    run.quotes.assert_not_called()
    plans = await run.tick(a, b, sec=30)
    assert set(plans) == {CALL, PUT} and len(run.messages) == 2
    assert plans[CALL]["bid_floor"] == "1.30" and plans[CALL]["upper"] == ["51.00"]
    assert plans[CALL]["lower"] == ["49.00"] and run.path.stat().st_mode & 0o777 == 0o600
    await run.tick(a, b, sec=60)
    assert not run.quotes.call_args.args[3]
    assert len(run.messages) == 2
    assert list(await run.tick(b, sec=90)) == [PUT]
    assert run.quotes.call_args.args[2] == (PUT,)
    assert await run.tick(sec=120) == {}
    assert json.loads(run.path.read_text())["mode"] == "auto"
    assert run.quotes.call_count == 3
    assert (await run.tick(a, sec=150))[CALL]["message_id"] == 3


@pytest.mark.asyncio
async def test_put_break_and_premium_coalesce_once_with_missing_spot_for_another(run):
    p = position(PUT)
    x = position("US.SPXW270111C6000000")
    run.bad.add(x.instrument_code)
    plans = await run.tick(p, x)
    assert plans[x.instrument_code]["upper"] == []
    assert "指数关键位" in str(run.messages[-1].embeds[0].to_dict())
    run.close = 52
    run.bid = "1.25"
    await run.tick(p, x, sec=300)
    assert len(run.messages) == 4
    card = run.messages[-2].embeds[0]
    assert "正股突破 $51" in card.description and "期权买一降至 $1.3" in card.description
    assert card.colour.value == RED
    assert "期权买一降至" in run.messages[-1].embeds[0].description
    run.close = 50
    run.bid = "1.50"
    await run.tick(p, x, sec=600)
    run.close = 52
    run.bid = "1.25"
    await run.tick(p, x, sec=900)
    assert len(run.messages) == 4


@pytest.mark.asyncio
async def test_changed_cost_updates_card_and_rebases_without_fake_crossing(run):
    await run.tick(position())
    run.bid = "1.60"
    plans = await run.tick(position(qty="4", cost="1.55"), sec=30)
    assert len(run.messages) == 1 and plans[CALL]["bid_floor"] == "1.09"
    edit = run.messages[0].edit
    assert "4 张" in edit.await_args.kwargs["embed"].description
    run.bid = "1.30"
    await run.tick(position(qty="2", cost="1.55"), sec=60)
    assert edit.await_count == 2
    run.bid = "1.55"
    await run.tick(position(qty="2", cost="1.55"), sec=90)
    assert "回到成本 $1.55" in run.messages[-1].embeds[0].description


@pytest.mark.asyncio
async def test_same_contract_reopens_between_snapshots(run):
    a = position()
    fills = (fill("raw-secret", "BUY", 2),)
    await run.tick(a, fills=fills)
    run.bid = "1.25"
    await run.tick(a, sec=30, fills=fills)
    assert len(run.messages) == 2 and "raw-secret" not in run.path.read_text()
    fills += (fill("closed", "SELL", 2, 32), fill("entry", "BUY", 2, 37))
    plans = await run.tick(a, sec=60, fills=fills[::-1])
    assert len(run.messages) == 3 and not plans[CALL]["sent"]
    await run.tick(a, sec=90, fills=fills)
    assert len(run.messages) == 3


@pytest.mark.asyncio
async def test_mixed_shares_combos_no_leg_or_wrong_side_alerts(run):
    combo = position(COMBO, strategy_type="BUTTERFLY", position_type="COMBINED")
    leg = position(position_type="LEG")
    share = position(STOCK, cost="44")
    short = position(PUT, qty="-2")
    plans = await run.tick(combo, leg, share, short, position("HK.ABC"))
    assert set(plans) == {COMBO, STOCK, PUT}
    assert not any("bid_floor" in plan or "bid" in plan for plan in plans.values())
    assert run.quotes.call_args.args[2] == (STOCK, PUT)
    assert "蝶式" in run.messages[0].embeds[0].title
    assert "2 股" in run.messages[1].embeds[0].description
    run.close = 48
    await run.tick(combo, leg, share, short, sec=300)
    assert all("正股跌破" in m.embeds[0].description for m in run.messages[3:])


@pytest.mark.asyncio
async def test_expiry_overnight_new_session_missing_data(run):
    same = position("US.ABC270111C50000")
    later = position()
    run.bid = None
    run.bad.add(CALL)
    await run.tick(same, later)
    run.bid = "1.50"
    run.bad.clear()
    plans = await run.tick(same, later, sec=30)
    assert len(run.messages) == 2 and plans[CALL]["lower"]
    run.messages[1].edit.assert_awaited_once()
    assert list(await run.tick(same, later, sec=21600)) == [CALL]
    assert run.quotes.call_count == 2
    plans = await run.tick(later, sec=86400)
    assert plans[CALL]["message_id"] == 3 and len(run.messages) == 3


@pytest.mark.asyncio
async def test_private_scope_stale_and_race(run):
    p = position()
    with pytest.raises(PermissionError):
        await run.tick(p, acct="another")
    with pytest.raises(PermissionError):
        await run.tick(replace(p, account_ref="another"))
    await run.tick(p, age=31)
    run.private.side_effect = PermissionError()
    with pytest.raises(PermissionError):
        await run.tick(p)
    run.quotes.assert_not_called()
    run.private.side_effect = None

    def disable(*args):
        run.path.write_text('{"stopped":true}')
        return {CALL: PositionQuote(D(50), D(2))}

    run.quotes.side_effect = disable
    await run.tick(p, sec=30)
    assert json.loads(run.path.read_text()) == {"stopped": True}
    run.room.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_lost_discord_receipt_and_failed_contract_do_not_block_other_plans(run):
    send = run.room.send.side_effect

    async def first_timeout(**kwargs):
        await send(**kwargs)
        raise TimeoutError

    run.room.send.side_effect = [TimeoutError, TimeoutError]
    await run.tick(position(), position(PUT))
    run.room.send.side_effect = first_timeout
    await run.tick(position(), position(PUT), sec=30)
    run.room.send.side_effect = send
    plans = await run.tick(position(), position(PUT), sec=60)
    assert len(run.messages) == 2 and plans[PUT]["message_id"] == 2
    run.room.send.side_effect = [TimeoutError, Mock()]
    run.bid = "1.10"
    plans = await run.tick(position(), position(PUT), sec=90)
    assert plans[CALL]["pending"] and not plans[PUT].get("pending")
    run.room.send.side_effect = send
    run.bid = "1.60"
    plans = await run.tick(position(), position(PUT), sec=120)
    assert plans[CALL]["sent"] and len(run.messages) == 3


@pytest.mark.parametrize(("qty", "side"), [(-2, "N/A"), (2, "SHORT"), (-2, "SHORT")])
def test_short_positions_never_receive_long_premium_alerts(qty, side):
    import pandas as pd

    from app.bot.position_plans import targets
    from app.domain.personal_execution import PersonalBrokerEnvironment
    from app.integrations.moomoo_activity import MoomooActivityReader

    r = MoomooActivityReader(
        host="test", port=1, environment=PersonalBrokerEnvironment.REAL, security_firm="FUTUCA"
    )
    ctx = Mock()
    ctx.position_list_query.return_value = (
        0,
        pd.DataFrame([dict(code=PUT, qty=qty, position_side=side, average_cost=2)]),
    )
    positions = r._read_positions(ctx, {"TrdEnv": Mock(), "RET_OK": 0}, 1, ACCOUNT)
    assert positions[0].quantity == -2
    snap = ActivitySnapshot((ActivityAccount(ACCOUNT, None, None, None),), positions, (), (), START)
    assert not targets(snap, START, TradingCalendarService())[PUT].long_option
