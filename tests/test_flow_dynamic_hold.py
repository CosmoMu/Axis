"""Quote-only checkpoints and runners, with the old 15-minute plan on the same books."""

from dataclasses import replace
from datetime import date, datetime, timedelta
from json import dumps, loads
from unittest.mock import AsyncMock

import pytest

from app.bot.cogs.flow import shared_signal
from app.integrations.flow_quotes import FlowQuotes, OptionQuote, PollQuotes
from app.services.flow import DYNAMIC_HOLD, advance, budget_trade, needs_quotes
from app.services.flow_plan import premium_targets
from app.services.flow_strategy import Bar, Signal
from app.services.trading_calendar import ET

T = datetime(2026, 12, 17, 10, 30, tzinfo=ET)
M = timedelta(minutes=1)
CLOSE = T.replace(hour=16, minute=0)
Q = OptionQuote(
    "US.AMD261218C100000", 1.98, 2, T + timedelta(seconds=4), "AMD", date(2026, 12, 18), 100, "CALL"
)


def bar(n, price=100.2, **values):
    return replace(Bar(T + n * M, price, price + 0.1, price - 0.1, price, 1000), **values)


def setup(side="CALL", price=2.0, *, dynamic=True):
    d = 1 if side == "CALL" else -1
    q = replace(Q, code=f"US.AMD261218{side[0]}100000", side=side, bid=price - 0.02, ask=price)
    signal = Signal("trend", T, side, 100, 100 - d * 2, 100 + d * 3, 15, "breakout")
    rows = [bar(n, 99.9 if d > 0 else 100.1) for n in range(-20, 0)] + [bar(0, 100)]
    t = budget_trade(signal, q, premium_targets(), rows, 1.8, None, dynamic=dynamic)
    return t


async def poll(t, n, bid, rows, *, second=8, close=CLOSE):
    # Simulate each poll in a new process restored from the JSON session.
    item = loads(dumps(t))
    now = T + n * M + timedelta(seconds=second)
    source = AsyncMock(spec=FlowQuotes)
    source.journal = None
    q = replace(
        Q,
        code=item["code"],
        side=item["signal"]["direction"],
        timestamp=now,
        bid=bid or 0,
        ask=round((bid or 0) + 0.01, 4),
    )
    source.quotes.return_value = {q.code: q} if bid is not None else {}
    await advance(
        {"trades": [item]},
        {"AMD": rows},
        PollQuotes(source),
        now,
        close,
        weighted=True,
        quotes_only=True,
        budgeted=True,
    )
    assert source.quotes.await_count <= 1
    return item


@pytest.mark.asyncio
@pytest.mark.parametrize("side,price", [("CALL", 100.2), ("PUT", 99.8)])
async def test_price_and_bar_must_both_confirm_every_minute_until_tp1(side, price):
    t = setup(side)
    assert t["hold_rule"] == DYNAMIC_HOLD and t["breakout_level"] == 100
    t = await poll(t, 15, 2.1, [bar(15, price)])
    assert "exit" not in t and t["comparisons"]["risk30"]["reason"] == "TIME"
    assert t["comparisons"]["risk30"]["exit"] == 2.1
    assert t["plan"]["sl"] == 1.785 and not t["plan"]["can_add"]
    ext = t["extended_at"]
    # A second poll in the same minute does not re-evaluate the checkpoint.
    t = await poll(t, 15, 1.99, [bar(15, price)], second=17)
    assert "reason" not in t
    t = await poll(t, 16, 2.2, [bar(15, price), bar(16, price)])
    assert t["extended_at"] == ext and t["plan"]["sl"] == 1.87
    t = await poll(t, 17, 2.14, [bar(17, 100)])
    assert t["reason"] == "HOLD_WEAK" and t["hold_note"] == "收盘未守住突破位"
    assert t["exit"] == 2.14 and not needs_quotes(t)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bid,price,reason",
    [
        (2, 100.2, "HOLD_WEAK"),
        (1.99, 99.9, "HOLD_WEAK"),
        (2.05, 99.9, "HOLD_WEAK"),
        (1.4, 100.2, "PREMIUM_SL"),
    ],
)
async def test_checkpoint_flat_loss_weak_or_premium_stop(bid, price, reason):
    t = await poll(setup(), 15, bid, [bar(15, price)])
    assert t["reason"] == reason and t["exit"] == bid
    if reason == "HOLD_WEAK":
        assert ("买一" in t["hold_note"]) == (bid <= 2)
        assert ("突破位" in t["hold_note"]) == (price <= 100)


@pytest.mark.asyncio
async def test_use_added_basis_not_original_entry_and_never_reset_the_clock():
    t = setup(price=1.6)
    t = await poll(t, 6, 1.8, [bar(6, 100.8)])
    assert t["plan"]["basis"] == 1.67
    t = await poll(t, 15, 1.65, [bar(15)])
    assert t["reason"] == "HOLD_WEAK" and t["hold_note"] == "买一未高于持仓均价"


@pytest.mark.asyncio
@pytest.mark.parametrize("ask", [1.0, 2.0, 3.5])
async def test_tp1_on_checkpoint_tp2_one_runner_target_no_longer_closes_it(ask):
    t = await poll(setup(price=ask), 15, round(ask * 1.2, 2), [bar(15)])
    assert t["plan"]["stage"] == 1 and "reason" not in t
    assert t["comparisons"]["risk30"]["reason"] == "TIME"
    t = await poll(t, 16, round(ask * 1.4, 2), [bar(15), bar(16, 103.1)])
    assert "exit" not in t and t["plan"]["remaining"] == 1
    assert t["plan"]["events"][-1]["action"] == "TP2"
    assert t["plan"]["events"][-1]["qty"] == (1 if ask == 1 else 0)
    t = await poll(t, 45, round(ask * 1.8, 2), [bar(15), bar(16, 103.1), bar(45, 102)])
    assert t["plan"]["sl"] == pytest.approx(ask * 1.8 * 0.85)
    t = await poll(t, 46, round(ask * 1.5, 2), [bar(46, 102)])
    assert t["reason"] == "TRAIL_SL" and t["plan"]["exit_qty"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("side,bad", [("CALL", 99.9), ("PUT", 100.1)])
async def test_gap_over_both_tps_protects_last_lot_then_two_consecutive_failures(side, bad):
    t = await poll(setup(side), 2, 2.9, [bar(2, 100)])
    assert "exit" not in t and t["plan"]["stage"] == 2
    assert t["plan"]["events"][0]["qty"] == 1
    t = await poll(t, 15, 2.85, [bar(2, 100), bar(13, bad), bar(14, 100), bar(15, bad)])
    assert "reason" not in t
    t = await poll(t, 16, 2.8, [bar(15, bad), bar(16, bad)])
    assert t["reason"] == "REVERSAL" and t["exit"] == 2.8


@pytest.mark.asyncio
async def test_original_stop_remains_binding_and_target_applies_before_tp1():
    t = await poll(setup(), 2, 2.1, [bar(2, 103.1)])
    assert t["reason"] == "TP"
    t = await poll(setup(), 2, 2.5, [bar(2)])
    t = await poll(t, 3, 2.6, [bar(3, 100, low=97.9)])
    assert t["reason"] == "SL"


@pytest.mark.asyncio
async def test_missing_quote_no_retroactive_extension_or_fake_exit():
    t = await poll(setup(), 15, None, [bar(15)])
    assert "reason" not in t and needs_quotes(t)
    t = await poll(t, 16, 3.2, [bar(15), bar(16)])
    assert t["reason"] == "HOLD_DATA" and t["unpriced"] and "exit" not in t
    assert t["trigger"] == (T + 15 * M).isoformat()
    assert "extended_at" not in t
    healthy = await poll(setup(), 15, 2.1, [bar(15)])
    missed = await poll(healthy, 17, 3.1, [bar(17)])
    assert missed["reason"] == "HOLD_DATA" and missed["unpriced"]


@pytest.mark.asyncio
async def test_late_bar_within_minute_or_missing_on_retry():
    first = await poll(setup(), 15, 2.1, [])
    assert "reason" not in first and "extended_at" not in first
    ok = await poll(first, 15, 2.12, [bar(15)], second=18)
    assert ok["extended_at"]
    missing = await poll(first, 15, 2.12, [], second=18)
    assert missing["reason"] == "HOLD_DATA" and missing["exit"] == 2.12


@pytest.mark.asyncio
@pytest.mark.parametrize("close", [CLOSE, CLOSE.replace(hour=13)])
async def test_runner_ends_two_minutes_before_actual_calendar_close(close):
    t = await poll(setup(price=3.5), 2, 4.99, [bar(2)], close=close)
    t = await poll(t, (close - T) // M - 2, 5.3, [], close=close)
    assert t["reason"] == "CLOSE" and t["exit"] == 5.3
    assert not needs_quotes(t)


@pytest.mark.asyncio
async def test_legacy_and_control_strategy_are_frozen():
    old = setup(dynamic=False)
    assert not shared_signal(old, setup())
    assert not shared_signal(setup(), dict(setup(), breakout_level=101))
    timed = await poll(old, 15, 2.1, [bar(15)])
    assert timed["reason"] == "TIME" and "extended_at" not in timed
    final = await poll(old, 2, 2.91, [bar(2)])
    assert final["reason"] == "TP_FINAL"
