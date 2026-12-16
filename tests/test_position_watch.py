from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from app.bot.position_watch import evaluate
from app.integrations.moomoo_activity import ActivityPosition
from app.services.trading_calendar import ET

START = datetime(2027, 1, 11, 10, 0, 5, tzinfo=ET)


@pytest.fixture
def watch():
    return {
        "code": "US.ABC270115C50000",
        "upper": ["48.5", "50"],
        "lower": ["47", "46"],
        "bid_floor": "0.85",
    }


def tick(watch, minute, *, spot="48", close="48", bid="1.10", cost="1.25"):
    position = ActivityPosition(
        account_ref="test",
        instrument_code=watch["code"],
        quantity=Decimal("2"),
        average_cost=Decimal(cost),
        current_price=Decimal("1.35"),
        unrealized_pnl=None,
    )
    return evaluate(
        watch,
        position,
        spot=Decimal(spot),
        close=Decimal(close) if close is not None else None,
        bid=Decimal(bid) if bid is not None else None,
        now=START + timedelta(minutes=minute),
    )


@pytest.mark.parametrize(("close", "bid"), [("51", "1.30"), ("45", "0.75")])
def test_first_valid_observations_do_not_replay_old_crossings(watch, close, bid):
    assert not tick(watch, 0, close=None, bid=None)
    assert not tick(watch, 5, spot=close, close=close, bid=bid)
    assert not tick(watch, 10, spot=close, close=close, bid=bid)


@pytest.mark.parametrize(("price", "levels"), [("50.25", ("48.5", "50")), ("45.75", ("47", "46"))])
def test_only_completed_close_crosses_levels_and_can_skip_multiple(watch, price, levels):
    assert not tick(watch, 0)
    assert not tick(watch, 1, spot=price)
    assert not tick(watch, 2, spot=price, close=None)
    messages = tick(watch, 5, close=price, bid=None)
    for level in levels:
        assert level in " ".join(messages)


def test_same_day_recross_is_silent_but_overnight_gap_counts(watch):
    assert not tick(watch, 0)
    assert "48.5" in " ".join(tick(watch, 5, close="48.70"))
    assert not tick(watch, 10)
    assert not tick(watch, 15, close="48.80")
    assert not tick(watch, 20)
    assert "48.5" in " ".join(tick(watch, 24 * 60, close="48.90"))


@pytest.mark.parametrize(("close", "bid"), [("49", "1.30"), ("46.5", "0.80")])
def test_returning_inside_the_range_is_not_a_breakout_or_bid_alert(watch, close, bid):
    assert not tick(watch, 0, spot=close, close=close, bid=bid)
    assert not tick(watch, 5)


@pytest.mark.parametrize(("bid", "level"), [("1.30", "1.25"), ("0.80", "0.85")])
def test_bid_alert_survives_missing_quote_and_deduplicates(watch, bid, level):
    assert not tick(watch, 0)
    assert not tick(watch, 1, bid=None)
    assert level in " ".join(tick(watch, 2, bid=bid, close=None))
    assert not tick(watch, 3)
    assert not tick(watch, 4, bid=bid)


def test_new_cost_rebases_bid_without_a_spurious_cost_alert(watch):
    assert not tick(watch, 0)
    assert not tick(watch, 1, cost="1.15", bid="1.30")
    assert not tick(watch, 2, cost="1.15", bid="1.05")
    assert "1.15" in " ".join(tick(watch, 3, cost="1.15", bid="1.20"))


def test_cost_change_does_not_suppress_stock_alert(watch):
    assert not tick(watch, 0)
    assert "48.5" in " ".join(tick(watch, 5, close="48.70", cost="1.15"))


@pytest.fixture
def live(tmp_path, monkeypatch, watch):
    import json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from app.bot import position_watch as mod
    from app.integrations.moomoo_activity import ActivityAccount, ActivitySnapshot
    from app.services.trading_calendar import TradingCalendarService

    path = tmp_path / "sample"
    watch.update(
        guild_id=1,
        channel_id=3,
        account_ref="fake",
        bid="1",
        cost="1.25",
        close="46.90",
        recovery=True,
    )
    path.write_text(json.dumps(watch))
    now = START

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(mod, "datetime", Clock)
    quote = Mock(return_value=(Decimal(48), Decimal("1.30"), Decimal("47.12")))
    monkeypatch.setattr(mod, "read_quote", quote)
    pos = ActivityPosition(
        "fake",
        watch["code"],
        Decimal(2),
        Decimal("1.25"),
        Decimal("1.32"),
        Decimal("14.00"),
        Decimal("5.6"),
    )
    snap = ActivitySnapshot((ActivityAccount("fake", None, None, None),), (pos,), (), (), now)
    channel = Mock()
    channel.send = AsyncMock()

    async def history(limit):
        for m in []:
            yield m

    channel.history = history
    private = Mock(return_value=channel)
    monkeypatch.setattr(mod, "private_channel", private)
    bot = Mock()
    ids = {"guild_id": 1, "channels": {"one_k_challenge": 3}}

    def instance():
        return mod.PositionWatch(path, ids, "test", 1)

    cal = TradingCalendarService()
    return SimpleNamespace(**locals())


@pytest.mark.asyncio
async def test_restart_and_coalesced_notification(live):
    await live.instance().tick(live.bot, live.snap, live.cal, live.now)
    live.channel.send.assert_awaited_once()
    args = live.channel.send.await_args.kwargs
    assert not args["allowed_mentions"].everyone
    card = args["embed"]
    assert "正股收回 $47" in card.description and "期权买一回到成本 $1.25" in card.description
    assert "2 张" in card.fields[0].name and "+$14" in card.fields[0].value
    assert "fake" not in str(card.to_dict())
    await live.instance().tick(live.bot, live.snap, live.cal, live.now)
    live.channel.send.assert_awaited_once()
    assert live.quote.call_args.args[-1] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["flat", "expiry", "short", "combo", "wrong", "expired"])
async def test_permanent_stop(live, reason):
    from dataclasses import replace

    snap, now = live.snap, live.now
    if reason in {"expiry", "expired"}:
        now = now.replace(day=15 if reason == "expiry" else 16, hour=16)
        snap = replace(snap, observed_at=now)
    else:
        overrides = {
            "short": {"quantity": Decimal(-1)},
            "combo": {"strategy_type": "VERTICAL"},
            "wrong": {"instrument_code": "US.ABC270115C54000"},
        }
        pos = () if reason == "flat" else (replace(live.pos, **overrides[reason]),)
        snap = replace(snap, positions=pos)
    await live.instance().tick(live.bot, snap, live.cal, now)
    assert live.json.loads(live.path.read_text()) == {"stopped": True}
    await live.instance().tick(live.bot, live.snap, live.cal, live.now)
    live.quote.assert_not_called()
    live.channel.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_channel_exposed_account_changed_or_old_snapshot(live):
    from dataclasses import replace

    original = live.path.read_bytes()
    obj = live.instance()
    with pytest.raises(PermissionError):
        await obj.tick(live.bot, replace(live.snap, accounts=()), live.cal, live.now)
    await obj.tick(live.bot, live.snap, live.cal, live.now + timedelta(minutes=1))
    live.quote.assert_not_called()
    live.private.side_effect = PermissionError()
    with pytest.raises(PermissionError):
        await obj.tick(live.bot, live.snap, live.cal, live.now)
    assert live.path.read_bytes() == original
    live.channel.send.assert_not_awaited()
