"""Causality, exposure and cash checks shared by all FLOW shadow variants."""

from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from app.integrations.flow_quotes import OptionQuote
from app.services import flow_portfolio as portfolio
from app.services.flow_slots import VARIANTS, entry_size, slots_account
from app.services.flow_strategy import Bar, Signal
from app.services.trading_calendar import ET

T = datetime(2026, 12, 10, 10, 15, tzinfo=ET)
MINUTE = timedelta(minutes=1)
TOMORROW = T + timedelta(days=1)


def ticket(
    symbol, at=T, *, score=90, price=1, final=None, hold=2, side="CALL", family="first", rank=0
):
    sign = 1 if side == "CALL" else -1
    signal = Signal(family, at, side, 100, 100 - sign, 100 + 1.5 * sign, hold, "")
    code = f"US.{symbol}261211{side[0]}100000"
    bars, quotes = {}, {}
    for i in range(1, hold + 1):
        when = at + i * MINUTE
        bars[when] = Bar(when, 100, 100.3, 99.7, 100, 100)
        bid = final if i == hold and final is not None else price
        quotes[when] = OptionQuote(
            code, bid, bid + 0.01, when + timedelta(seconds=7), symbol, TOMORROW.date(), 100, side
        )
    components = dict.fromkeys(portfolio.DEFAULT_WEIGHTS, score)
    return portfolio.Ticket(symbol, signal, code, price, 1.5, rank, components, bars, quotes)


def pool(*tickets):
    result = {}
    for t in tickets:
        at = t.signal.ts
        result.setdefault(at.date(), {}).setdefault(at, []).append(t)
    return result


def history(t, minutes=30, factor=1):
    for i in range(minutes + 1):
        when = t.signal.ts - i * MINUTE
        close = 100 + factor * (i % 3) / 10
        t.bars[when] = Bar(when, close, close, close, close, 100)
    return t


def test_sizing_rounds_down_and_respects_cash_commission_and_depth():
    t = ticket("SPY", price=0.5)
    assert entry_size(t) == 6
    assert entry_size(t, room=199.99) == 3
    assert entry_size(t, cash=152) == 3
    assert entry_size(t, cash=151.94) == 2
    assert entry_size(t, cash=50.99) == 0
    for price in (0.49, 3.01, float("nan")):
        assert entry_size(ticket("SPY", price=price)) == 0
    t.book = replace(t.quotes[T + MINUTE], timestamp=T, bid=0.49, ask=0.50, ask_size=3, bid_size=2)
    assert slots_account(pool(t), "single")[0]["quantity"] == 2
    t.book = replace(t.book, ask_size=1)
    assert slots_account(pool(t), "single")[0]["quantity"] == 1
    t.book = replace(t.book, ask_size=0)
    assert not slots_account(pool(t), "single")
    t.book = replace(t.book, ask_size=5, delta=0.95)
    assert not slots_account(pool(t), "single")


@pytest.mark.parametrize(
    "overrides",
    [
        {"timestamp": T + MINUTE},
        {"received_at": T + MINUTE},
        {"symbol": "QQQ"},
        {"side": "PUT"},
        {"code": "US.SPY261211C101000"},
    ],
)
def test_live_entry_book_must_belong_to_the_contract_and_decision_minute(overrides):
    t = ticket("SPY")
    book = replace(t.quotes[T + MINUTE], timestamp=T, bid=0.99, ask=1.00)
    t.book = replace(book, **overrides)
    assert not slots_account(pool(t), "single")


def test_rank_only_affordable_strikes_and_never_duplicate_an_underlying():
    strong = ticket("NVDA", price=3, score=95)
    near = ticket("AMD", price=2.01)
    next_nearest = ticket("AMD", price=0.99, rank=0.01, family="trend")
    far = ticket("AMD", price=1, rank=0.1)
    data = pool(
        far,
        strong,
        near,
        ticket("NVDA", score=94, family="trend"),
        next_nearest,
        ticket("SPY", score=64.99),
        ticket("QQQ", score=99, family="sweep"),
    )
    rows = slots_account(data, "dual")
    assert sorted((r["symbol"], r["quantity"], r["entry"]) for r in rows) == [
        ("AMD", 2, 0.99),
        ("NVDA", 1, 3),
    ]
    first, second = sorted(rows, key=lambda r: r["slot"])
    assert (first["competing"], first["combined"], first["cash_left"]) == (2, 300, 699)
    assert (second["competing"], second["combined"], second["cash_left"]) == (1, 498, 499.7)
    assert second["family"] == "trend" and second["other"] == "NVDA"
    assert [r["symbol"] for r in slots_account(data, "single")] == ["NVDA"]
    with pytest.raises(ValueError):
        slots_account(data, "unregistered")


def test_variants_are_independent_and_apply_thresholds_only_to_actual_overlap():
    base = history(ticket("NVDA", score=93))
    aligned = history(ticket("QQQ", score=80))
    hedge = history(ticket("AMD", score=65, side="PUT"))
    data = pool(base, aligned, hedge)
    names = {variant: {r["symbol"] for r in slots_account(data, variant)} for variant in VARIANTS}
    assert names == {
        "single": {"NVDA"},
        "dual": {"NVDA", "QQQ"},
        "dual_score80": {"NVDA", "QQQ"},
        "dual_corr": {"NVDA", "AMD"},
    }
    aligned.components = dict.fromkeys(portfolio.DEFAULT_WEIGHTS, 79.999)
    rows = slots_account(
        pool(base, aligned, ticket("TSLA", T + 3 * MINUTE, score=65)), "dual_score80"
    )
    assert [(r["symbol"], r["slot"]) for r in rows] == [("NVDA", 1), ("TSLA", 1)]
    inverse_put = history(ticket("AMD", side="PUT"), factor=-1)
    assert len(slots_account(pool(base, inverse_put), "dual_corr")) == 1


def test_correlation_needs_20_paired_adjacent_returns_and_excludes_later_bars():
    held = history(ticket("SPY", score=95, hold=15), minutes=35)
    other = history(ticket("QQQ", side="PUT", hold=15), minutes=20)
    for i in range(1, 16):
        at = T + i * MINUTE
        held.bars[at] = replace(held.bars[at], close=100 + 0.25 * (-1) ** i)
        other.bars[at] = replace(other.bars[at], close=100 - 0.25 * (-1) ** i)
    data = pool(held, other)
    row = next(r for r in slots_account(data, "dual_corr") if r["slot"] == 2)
    assert (row["corr_samples"], row["correlation"]) == (20, -1)
    del other.bars[T - 10 * MINUTE]
    assert len(slots_account(data, "dual_corr")) == 1
    raw = next(r for r in slots_account(data, "dual") if r["slot"] == 2)
    assert raw["corr_samples"] == 18 and raw["correlation"] is None
    history(other, minutes=35)
    row = next(r for r in slots_account(data, "dual_corr") if r["slot"] == 2)
    assert row["corr_samples"] == 30
    history(other, factor=0)
    assert len(slots_account(data, "dual_corr")) == 1


@pytest.mark.parametrize(("rho", "expected"), [(0.699, 2), (0.700, 1), (0.701, 1)])
def test_exposure_cutoff_is_inclusive(rho, expected):
    # Orthogonal, zero-mean return vectors of equal length give a known correlation.
    held, other = ticket("NVDA", score=95), ticket("SPY")
    a = b = 100
    for i in range(21):
        if i:
            change = 0.001 * (-1) ** i
            x, z = (change, 0) if i <= 10 else (0, change)
            a *= 1 + x
            b *= 1 + rho * x + (1 - rho**2) ** 0.5 * z
        when = T + (i - 20) * MINUTE
        held.bars[when] = Bar(when, a, a, a, a, 100)
        other.bars[when] = Bar(when, b, b, b, b, 100)
    assert len(slots_account(pool(held, other), "dual_corr")) == expected


def test_a_later_gap_does_not_cancel_an_earlier_entry_or_close_the_other_position():
    broken = ticket("NVDA", hold=5)
    del broken.quotes[T + 4 * MINUTE]
    other = ticket("SPY", T + MINUTE, hold=5, final=1.1)
    late = ticket("QQQ", T + 7 * MINUTE)
    rows = slots_account(pool(broken, other, late), "dual")
    assert [r["symbol"] for r in rows] == ["NVDA", "SPY"]
    assert rows[0]["missing_at"] == (T + 4 * MINUTE).isoformat()
    assert "net" not in rows[0] and rows[1]["net"] == 17.39
    assert portfolio.stats(rows)["missing"] == 1
    assert len(slots_account(pool(broken, other, late), "dual", strict=False)) == 3


def test_delayed_exit_preserves_the_slot_until_the_first_observation():
    slow = ticket("NVDA")
    missing = slow.quotes.pop(T + 2 * MINUTE)
    slow.quotes[T + 4 * MINUTE] = replace(missing, timestamp=T + 4 * MINUTE)
    others = [ticket("AMD", T + i * MINUTE) for i in (3, 4, 5)]
    rows = slots_account(pool(slow, *others), "single", strict=False, delay=5)
    assert [r["ts"] for r in rows] == [T.isoformat(), (T + 5 * MINUTE).isoformat()]
    assert rows[0]["delay_min"] == 2


def test_unresolved_cost_reserved_across_profiles_and_no_sale_recycling():
    broken = ticket("NVDA", price=3)
    broken.quotes.clear()
    data = pool(
        broken,
        ticket("AAPL", TOMORROW, final=1.3),
        ticket("SPY", TOMORROW + 3 * MINUTE, final=1.2),
        ticket("AMD", TOMORROW + 6 * MINUTE, score=99, price=0.95),
        ticket("QQQ", TOMORROW + 6 * MINUTE, price=0.5),
    )
    rows = slots_account(data, "single", {T.date(): "market", TOMORROW.date(): "technical"})
    assert [r["symbol"] for r in rows] == ["NVDA", "AAPL", "SPY", "QQQ"]
    assert [r["cash_left"] for r in rows] == [699, 397.05, 95.1, 44.1]
    assert rows[-1]["profile"] == "technical" and rows[-1]["quantity"] == 1
    assert rows[-1]["priced_balance"] == portfolio.stats(rows)["priced_balance"]


def test_later_entry_exits_earlier_and_drawdown_follows_settlements():
    data = pool(
        ticket("NVDA", hold=4, final=1.08),
        ticket("QQQ", T + MINUTE, hold=1, final=0.9),
        ticket("SPY", T + 5 * MINUTE, price=2, final=1.8),
    )
    rows = slots_account(data, "dual")
    assert [r["symbol"] for r in rows] == ["QQQ", "NVDA", "SPY"]
    assert [r["priced_balance"] for r in rows] == [977.39, 997.48, 975.47]
    assert portfolio.stats(rows)["drawdown"] == 24.53


def test_realized_loss_halt_is_sticky_but_simultaneous_exits_settle_together():
    loss = ticket("AMD", score=99, price=2.5, final=2.02)
    win = ticket("SPY", price=2, final=2.6)
    late = ticket("QQQ", T + 5 * MINUTE)
    rows = slots_account(pool(loss, win, late), "dual")
    assert [r["symbol"] for r in rows] == ["AMD", "SPY", "QQQ"]
    assert rows[0]["net"] == -50.01
    assert rows[0]["priced_balance"] == rows[1]["priced_balance"] == 1007.98
    later_win = ticket("SPY", T + MINUTE, price=2, final=2.6)
    assert len(slots_account(pool(loss, later_win, late), "dual")) == 2


def test_consecutive_losses_halt_entries_even_below_the_dollar_limit():
    data = pool(
        ticket("SPY", price=3, final=3.01),
        ticket("NVDA", T + 3 * MINUTE),
        ticket("AMD", T + 6 * MINUTE),
    )
    rows = slots_account(data, "dual")
    assert len(rows) == 2 and all(-5 < r["net"] < 0 for r in rows)


def test_shared_cooldown_direction_lock_and_daily_limit():
    data = pool(
        ticket("NVDA", final=1.1),
        *(ticket("NVDA", T + i * MINUTE, final=1.1, family="trend") for i in (1, 17, 18, 36)),
        ticket("NVDA", T + 37 * MINUTE, side="PUT"),
        ticket("QQQ", T + 45 * MINUTE),
    )
    rows = slots_account(data, "dual")
    assert [r["ts"] for r in rows] == [(T + i * MINUTE).isoformat() for i in (0, 18, 37)]


def test_original_premium_locked_through_partial_exit_and_stress_includes_each_leg():
    first = ticket("NVDA", hold=4, final=1.3)
    for i in (1, 2, 3):
        at = T + i * MINUTE
        first.quotes[at] = replace(first.quotes[at], bid=1.2, ask=1.21)
    second = ticket("QQQ", T + 2 * MINUTE, price=0.9)
    rows = slots_account(pool(first, second), "dual")
    a, b = sorted(rows, key=lambda r: r["slot"])
    assert b["quantity"] == 2 and b["combined"] == 480
    assert (a["gross"], a["fees"], a["net"], a["stress"]) == (80, 4.27, 75.73, 68.93)
    assert a["added"] == 0
    stop = ticket("SPY", hold=6)
    at = T + MINUTE
    stop.quotes[at] = replace(stop.quotes[at], bid=0.7)
    assert slots_account(pool(stop), "single")[0]["reason"] == "PREMIUM_SL"
