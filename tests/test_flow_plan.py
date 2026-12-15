"""Deterministic option alert guidance, including restarts and skipped price levels."""

import json
import math
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest

from app.integrations.flow_quotes import OptionQuote
from app.services.flow_plan import PremiumTargets, premium_targets, start_plan, step_plan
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


@pytest.mark.parametrize("ask", [0.499, 5.00001, 0, -1, float("nan"), float("inf")])
def test_refuse_out_of_range_premium(ask):
    with pytest.raises(ValueError):
        start_plan(ask, targets=premium_targets(Decimal("1000")))


@pytest.mark.parametrize(
    ("equity", "initial", "total"),
    [
        ("0", 300, 500),
        ("200", 300, 500),
        ("1000", 300, 500),
        ("2500", 300, 500),
        ("2700", 300, 540),
        ("3000", 300, 600),
        ("3000.05", 300.01, 600.01),
        ("4000", 400, 800),
        ("7500", 750, 1500),
        ("10000", 1000, 2000),
    ],
)
def test_separate_targets_round_up_to_cent(equity, initial, total):
    t = premium_targets(Decimal(equity))
    assert (t.entry, t.total) == (Decimal(str(initial)), Decimal(str(total)))
    assert (t.equity is None) == (equity == "0")


@pytest.mark.parametrize("invalid", ["-1", "Infinity", "NaN"])
def test_invalid_reference_rejected(invalid):
    with pytest.raises(ValueError):
        premium_targets(Decimal(invalid))


def test_missing_balance_means_conditional_base_plan():
    assert premium_targets(None) == premium_targets(Decimal(0))
    plan = start_plan(1, targets=premium_targets())
    assert plan["conditional"] and plan["qty"] == 3
    assert step_plan(plan, _quote(1, 1.08, 1.10), confirmed=True) is None
    assert plan["remaining"] == 5 and plan["spent"] == 520


@pytest.mark.parametrize("policy", [None, "risk20"])
def test_all_cent_prices_round_each_stage_up_using_remaining_cost_only(policy):
    for balance in (300, 499, 500, 520, 1000, 2600, 4000, 10000):
        targets = premium_targets(Decimal(balance))
        for cents in range(50, 1001):
            ask = Decimal(cents) / 100
            qty = math.ceil(targets.entry / cents)
            spent = qty * cents
            if spent > targets.entry_limit:
                with pytest.raises(ValueError):
                    start_plan(float(ask), targets=targets)
                continue
            plan = start_plan(float(ask), targets=targets, policy=policy)
            assert plan["qty"] == qty and plan["spent"] == spent
            assert Decimal(spent - cents) < targets.entry <= spent
            high = Decimal(cents) * Decimal("1.15")
            book = _quote(1, float(ask * Decimal("1.08")), float(high / 100))
            assert step_plan(plan, book, confirmed=True) is None
            added_qty = math.ceil((targets.total - spent) / high)
            if spent + added_qty * high > balance or (policy and added_qty * high > spent):
                added_qty = 0
            assert plan["added_qty"] == added_qty
            assert plan["remaining"] == qty + added_qty
            assert Decimal(str(plan["spent"])) == spent + added_qty * high
            assert plan["spent"] <= balance
            if added_qty:
                assert spent + (added_qty - 1) * high < targets.total <= spent + added_qty * high
                if policy:
                    loss = plan["spent"] - plan["remaining"] * plan["sl"] * 100
                    assert loss <= spent * 0.20 + 1e-8


def test_trail_uses_pre_add_basis_and_survives_restart_without_lowering_sl():
    plan = start_plan(1, targets=premium_targets(), policy="risk20")
    assert step_plan(plan, _quote(1, 1.099, 1.1), confirmed=False) is None
    assert "trail_active" not in plan and plan["sl"] == 0.8
    assert step_plan(plan, _quote(2, 1.10, 1.10), confirmed=True) is None
    assert plan["added"] and plan["trail_active"]
    assert plan["sl"] == plan["events"][0]["sl"] == 0.936
    plan = json.loads(json.dumps(plan))
    assert step_plan(plan, _quote(3, 1.13), confirmed=False) is None
    assert plan["sl"] == 0.9605
    assert step_plan(plan, _quote(4, 1.02), confirmed=False) is None
    assert plan["sl"] == 0.9605
    assert step_plan(plan, _quote(5, 0.9605), confirmed=False) == "TRAIL_SL"


@pytest.mark.parametrize("policy", [None, "base20", "base25", "base30"])
def test_original_plans_hold_until_configured_stop(policy):
    plan = start_plan(1, targets=premium_targets(), policy=policy)
    stop = {None: 0.80, "base20": 0.80, "base25": 0.75, "base30": 0.70}[policy]
    assert step_plan(plan, _quote(1, 1.19), confirmed=False) is None
    assert plan["sl"] == stop
    assert step_plan(plan, _quote(2, stop + 0.01), confirmed=False) is None
    assert step_plan(plan, _quote(3, stop), confirmed=False) == "PREMIUM_SL"


def _custom(ask, entry, total):
    return start_plan(ask, targets=PremiumTargets(Decimal(entry), Decimal(total), None))


def test_confirmed_add_only_once_and_never_reprices_first_reference():
    plan = _custom(1, 100, 200)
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
    plan = _custom(1, 100, 200)
    assert step_plan(plan, _quote(1, 1.08, 1.11), confirmed=True) is None
    assert not plan["events"]
    assert step_plan(plan, _quote(2, 0.75, 1.05), confirmed=False) == "PREMIUM_SL"


def test_tp_after_add_uses_average_and_trails_without_duplicate_notifications():
    plan = _custom(0.8, 160, 240)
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
    plan = _custom(ask, 300 if ask == 1.5 else 200, 500)
    assert step_plan(plan, _quote(1, tp1), confirmed=True) is None
    assert plan["remaining"] == 1 and plan["sl"] == ask
    assert plan["events"][0]["qty"] == reduce_by
    assert step_plan(plan, _quote(2, tp2), confirmed=True) == "TP_FINAL"
    assert plan["remaining"] == 0 and plan["exit_qty"] == 1
    assert step_plan(plan, _quote(3, ask), confirmed=True) is None
    assert len(plan["events"]) == 1


def test_tp1_disables_add_even_if_price_retests_the_add_band():
    plan = _custom(0.5, 150, 200)
    assert step_plan(plan, _quote(1, 0.60), confirmed=True) is None
    assert step_plan(plan, _quote(2, 0.55), confirmed=True) is None
    assert plan["remaining"] == 2 and not plan["added"]
    assert step_plan(plan, _quote(3, 0.50), confirmed=True) == "PREMIUM_SL"


@pytest.mark.parametrize("add", [False, True])
def test_gap_across_both_targets_combines_reductions(add):
    plan = _custom(0.50, 150, 200)
    if add:
        assert step_plan(plan, _quote(1, 0.55), confirmed=True) is None
    assert step_plan(plan, _quote(2, 0.90), confirmed=True) is None
    assert plan["remaining"] == 1 and plan["sl"] == 0.765
    [event] = [e for e in plan["events"] if e["action"].startswith("TP")]
    assert (event["action"], event["qty"], event["price"]) == ("TP2", 2 + int(add), 0.90)


def test_gap_to_final_exit_does_not_also_announce_a_partial():
    plan = _custom(1.5, 300, 500)
    assert step_plan(plan, _quote(1, 2.2), confirmed=False) == "TP_FINAL"
    assert not plan["events"] and plan["exit_qty"] == 2


def test_invalid_duplicate_or_old_quotes_cannot_change_state_after_restart():
    plan = _custom(1, 100, 200)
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


def test_size_at_new_ask_rechecks_available_depth_and_equity():
    from dataclasses import replace

    plan = start_plan(1, targets=premium_targets(Decimal(520)))
    thin = replace(_quote(1, 1.08, 1.10), ask_size=1)
    assert step_plan(plan, thin, confirmed=True) is None and not plan["added"]
    assert step_plan(plan, _quote(2, 1.09, 1.12), confirmed=True) is None and not plan["added"]
    assert step_plan(plan, _quote(3, 1.08, 1.10), confirmed=True) is None
    assert plan["added_qty"] == 2 and plan["spent"] == 520
    assert plan["sl"] == pytest.approx(0.936)
    assert step_plan(plan, _quote(4, 1.09, 1.10), confirmed=True) is None
    assert len(plan["events"]) == 1


def test_restart_respects_legacy_add_cap_and_single_contract():
    old = _custom(1, 300, 500)
    for key in (
        "entry_target",
        "total_target",
        "allow_add",
        "added_qty",
        "conditional",
        "add_limit",
    ):
        old.pop(key)
    old["budget"] = 410
    assert step_plan(old, _quote(1, 1.09, 1.11), confirmed=True) is None and not old["added"]
    assert step_plan(old, _quote(2, 1.08, 1.10), confirmed=True) is None
    assert old["remaining"] == 4 and old["spent"] == 410
    old.pop("added_qty")
    assert step_plan(old, _quote(3, 1.23), confirmed=True) is None
    assert old["remaining"] == 2 and old["stage"] == 1


def test_large_multicontract_add_and_two_profit_levels_survive_restart():
    plan = start_plan(1, targets=premium_targets(Decimal("6000")))
    assert plan["qty"] == 6 and plan["entry_target"] == 600 and plan["total_target"] == 1200
    assert step_plan(plan, _quote(1, 1.09, 1.10), confirmed=True) is None
    assert plan["spent"] == 1260 and plan["basis"] == 1.05
    plan = json.loads(json.dumps(plan))
    assert step_plan(plan, _quote(2, 1.25), confirmed=True) is None and plan["stage"] == 0
    assert step_plan(plan, _quote(3, 1.26), confirmed=False) is None
    assert step_plan(plan, _quote(4, 1.47), confirmed=False) is None
    assert [(e["qty"], e["remaining"]) for e in plan["events"]] == [(6, 12), (6, 6), (1, 5)]
    assert plan["sl"] == 1.26
    assert step_plan(plan, _quote(5, 1.26), confirmed=False) == "PREMIUM_SL"
    assert plan["exit_qty"] == 5
