"""Deterministic option alert guidance, including restarts and skipped price levels."""

import json
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest

from app.integrations.flow_quotes import OptionQuote
from app.services.flow_plan import premium_limit, required_equity, start_plan, step_plan
from app.services.trading_calendar import ET

_START = datetime(2026, 12, 15, 10, 5, tzinfo=ET)


def _quote(second: int, bid: float, ask: float | None = None) -> OptionQuote:
    return OptionQuote(
        "US.SPY261218C650000",
        bid,
        bid if ask is None else ask,
        _START + timedelta(seconds=second),
        "SPY",
        date(2026, 12, 18),
        650,
        "CALL",
    )


@pytest.mark.parametrize("ask", [0.499, 6.00001, 0, -1, float("nan"), float("inf")])
def test_refuse_out_of_range_premium(ask):
    with pytest.raises(ValueError):
        start_plan(ask, budget=600)


@pytest.mark.parametrize(
    ("equity", "bound"),
    [
        ("0", None),
        ("0.01", 0),
        ("2499.99", 499.99),
        ("2500", 500),
        ("3000.04", 600),
        ("3000.05", 600.01),
    ],
)
def test_reference_equity_caps_premium_rounded_down(equity, bound):
    assert premium_limit(Decimal(equity)) == bound


def test_no_reference_reports_conditional_threshold_and_no_balance_assumption():
    assert premium_limit(None) is None
    with pytest.raises(ValueError):
        premium_limit(Decimal("-1"))
    plan = start_plan(2.70, budget=None)
    assert plan["qty"] == 2 and plan["budget"] is None
    assert required_equity(plan["spent"]) == 2700
    assert required_equity(540.01) == 2701
    assert step_plan(plan, _quote(1, 2.92, 3.00), confirmed=True) is None
    assert plan["added"] and required_equity(plan["spent"]) == 4200


def test_all_cent_prices_respect_cap_including_highest_allowed_add():
    for balance in (2500, 2700, 3000, 5000):
        cap = premium_limit(Decimal(balance))
        for cents in range(50, 1001):
            ask = Decimal(cents) / 100
            minimum_spent = ((500 + cents - 1) // cents) * cents
            if minimum_spent > cap:
                with pytest.raises(ValueError):
                    start_plan(float(ask), budget=cap)
                continue
            plan = start_plan(float(ask), budget=cap)
            assert plan["spent"] == minimum_spent
            can_add = plan["can_add"]
            high = ask * Decimal("1.15")
            book = _quote(1, float(ask * Decimal("1.08")), float(high))
            assert step_plan(plan, book, confirmed=True) is None
            assert plan["added"] is can_add
            assert plan["remaining"] == plan["qty"] + int(can_add)
            assert not plan["can_add"]
            expected = (ask * plan["qty"] + high * int(can_add)) * 100
            assert 500 <= Decimal(str(plan["spent"])) == expected <= cap


def test_confirmed_add_only_once_and_never_reprices_first_reference():
    plan = start_plan(1, budget=500, minimum=100)
    for second, (bid, ask, confirmed) in enumerate(
        [(1.0799, 1.10, True), (1.08, 1.10, False), (1.11, 1.1501, True), (1.15, 1.15, True)]
    ):
        assert step_plan(plan, _quote(second, bid, ask), confirmed=confirmed) is None
        assert plan["events"] == []
    quote = _quote(4, 1.08, 1.12)
    assert step_plan(plan, quote, confirmed=True) is None
    plan = json.loads(json.dumps(plan))
    assert plan["qty"] == 1 and plan["initial_ask"] == 1 and plan["spent"] == 212
    assert plan["events"] == [
        dict(
            action="ADD",
            qty=1,
            remaining=2,
            price=1.12,
            basis=1.06,
            sl=0.954,
            at=quote.timestamp.isoformat(),
        )
    ]
    assert step_plan(plan, _quote(5, 1.09), confirmed=True) is None
    assert len(plan["events"]) == 1
    assert step_plan(plan, _quote(6, 0.954), confirmed=True) == "PREMIUM_SL"
    assert plan["exit_qty"] == 2


def test_spread_screen_applies_to_add_but_never_blocks_stop(monkeypatch):
    monkeypatch.setattr("app.services.flow_plan.entry_spread_ok", lambda quote: False)
    plan = start_plan(1, budget=500, minimum=100)
    assert step_plan(plan, _quote(1, 1.08, 1.11), confirmed=True) is None
    assert not plan["events"]
    assert step_plan(plan, _quote(2, 0.75, 1.05), confirmed=False) == "PREMIUM_SL"


def test_tp_after_add_uses_average_and_trails_without_duplicate_notifications():
    plan = start_plan(0.8, budget=500, minimum=160)
    assert step_plan(plan, _quote(1, 0.87, 0.9), confirmed=True) is None
    assert plan["basis"] == pytest.approx(2.5 / 3)
    assert step_plan(plan, _quote(2, 0.99), confirmed=True) is None
    assert plan["stage"] == 0
    assert step_plan(plan, _quote(3, 1.00), confirmed=False) is None
    assert plan["stage"] == 1 and plan["sl"] == plan["basis"]
    assert step_plan(plan, _quote(4, 1.01), confirmed=True) is None
    assert step_plan(plan, _quote(5, 1.17), confirmed=False) is None
    assert plan["stage"] == 2 and plan["sl"] == 1.0
    assert plan["remaining"] == 1
    assert step_plan(plan, _quote(6, 1.60), confirmed=False) is None
    assert plan["sl"] == 1.36
    assert step_plan(plan, _quote(7, 1.40), confirmed=False) is None
    assert plan["sl"] == 1.36 and plan["peak"] == 1.60
    assert step_plan(plan, _quote(8, 1.36), confirmed=False) == "PREMIUM_SL"
    assert [(e["action"], e["qty"], e["remaining"], e["price"]) for e in plan["events"]] == [
        ("ADD", 1, 3, 0.90),
        ("TP1", 1, 2, 1.00),
        ("TP2", 1, 1, 1.17),
    ]
    assert plan["spent"] == 250 and plan["qty"] == 2 and plan["exit_qty"] == 1


@pytest.mark.parametrize(("ask", "tp1", "tp2", "reduce_by"), [(2, 2.4, 2.8, 0), (1.5, 1.8, 2.1, 1)])
def test_last_contract_protected_at_tp1_and_fully_released_at_tp2(ask, tp1, tp2, reduce_by):
    plan = start_plan(ask, budget=500, minimum=300 if ask == 1.5 else 200)
    assert step_plan(plan, _quote(1, tp1), confirmed=True) is None
    assert plan["remaining"] == 1 and plan["sl"] == ask
    assert plan["events"][0]["qty"] == reduce_by
    assert step_plan(plan, _quote(2, tp2), confirmed=True) == "TP_FINAL"
    assert plan["remaining"] == 0 and plan["exit_qty"] == 1
    assert step_plan(plan, _quote(3, ask), confirmed=True) is None
    assert len(plan["events"]) == 1


def test_tp1_disables_add_even_if_price_retests_the_add_band():
    plan = start_plan(0.5, budget=500, minimum=150)
    assert step_plan(plan, _quote(1, 0.60), confirmed=True) is None
    assert step_plan(plan, _quote(2, 0.55), confirmed=True) is None
    assert plan["remaining"] == 2 and not plan["added"]
    assert step_plan(plan, _quote(3, 0.50), confirmed=True) == "PREMIUM_SL"


@pytest.mark.parametrize("add", [False, True])
def test_gap_across_both_targets_combines_reductions(add):
    plan = start_plan(0.50, budget=500, minimum=150)
    if add:
        assert step_plan(plan, _quote(1, 0.55), confirmed=True) is None
    assert step_plan(plan, _quote(2, 0.90), confirmed=True) is None
    assert plan["remaining"] == 1 and plan["sl"] == 0.765
    [event] = [e for e in plan["events"] if e["action"].startswith("TP")]
    assert (event["action"], event["qty"], event["price"]) == ("TP2", 2 + int(add), 0.90)


def test_gap_to_final_exit_does_not_also_announce_a_partial():
    plan = start_plan(1.5, budget=500, minimum=300)
    assert step_plan(plan, _quote(1, 2.2), confirmed=False) == "TP_FINAL"
    assert not plan["events"] and plan["exit_qty"] == 2


def test_invalid_duplicate_or_old_quotes_cannot_change_state_after_restart():
    plan = start_plan(1, budget=500, minimum=100)
    assert step_plan(plan, _quote(2, 1.08), confirmed=False) is None
    snapshot = json.loads(json.dumps(plan))
    for quote in (
        _quote(1, 0.7),
        _quote(2, 1.08),
        _quote(3, 0),
        _quote(4, 2, 1),
        _quote(5, 1, float("nan")),
    ):
        assert step_plan(plan, quote, confirmed=True) is None
        assert plan == snapshot


@pytest.mark.parametrize(
    ("ask", "budget", "minimum", "qty", "reserve"),
    [
        (1, 700, 500, 5, True),
        (1, 614.99, 500, 5, False),
        (1, 615, 500, 5, True),
        (1.35, 700, 500, 4, True),
        (1.35, 540, 500, 4, False),
        (0.50, 500, 500, 10, False),
        (4, 1000, 500, 2, False),
        (5, 1200, 500, 1, True),
        (6, 600, 500, 1, False),
    ],
)
def test_custom_limits_choose_whole_contracts(ask, budget, minimum, qty, reserve):
    plan = json.loads(json.dumps(start_plan(ask, budget=budget, minimum=minimum)))
    assert plan["qty"] == qty and plan["can_add"] is reserve
    assert plan["minimum"] == minimum <= plan["spent"] <= budget == plan["budget"]
    if minimum:
        assert (qty - 1) * 100 * ask < minimum
    bid, high = (float(Decimal(str(ask)) * Decimal(m)) for m in ("1.08", "1.15"))
    assert step_plan(plan, _quote(1, bid, high), confirmed=True) is None
    assert plan["added"] is reserve
    assert plan["spent"] == pytest.approx((qty * ask + int(reserve) * high) * 100)
    assert plan["spent"] <= budget


@pytest.mark.parametrize(
    ("ask", "budget", "minimum"),
    [
        (1.35, 539.99, 500),
        (3, 500, 500),
        (4, 399, 0),
        (1, 200, 201),
        (1, 200, -1),
        (1, float("inf"), 1),
        (1, 200, float("nan")),
        (1, 0, 0),
        (1, None, 0),
        (1, 600, 0),
        (0.499, 500, 500),
    ],
)
def test_unreachable_or_invalid_custom_limits_rejected(ask, budget, minimum):
    with pytest.raises(ValueError):
        start_plan(ask, budget=budget, minimum=minimum)


def test_large_custom_position_still_scales_out_in_two_stages():
    plan = start_plan(1, budget=700, minimum=500)
    assert step_plan(plan, _quote(1, 1.10, 1.12), confirmed=True) is None
    assert plan["spent"] == 612 and plan["basis"] == 1.02
    assert step_plan(plan, _quote(2, 1.224), confirmed=False) is None
    assert step_plan(plan, _quote(3, 1.428), confirmed=False) is None
    assert [(e["qty"], e["remaining"]) for e in plan["events"]] == [(1, 6), (3, 3), (1, 2)]
    assert plan["sl"] == 1.224
    assert step_plan(plan, _quote(4, 1.224), confirmed=False) == "PREMIUM_SL"
    assert plan["exit_qty"] == 2
