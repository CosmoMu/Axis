"""Offline ETF session fixtures. No quote feed, broker, bot or database."""

import json
from copy import deepcopy

import pytest

from app.services.flow_etf_review import etf_review
from app.services.flow_plan import premium_targets, start_plan


def _trade(exit_price=2, minute=10, **extra):
    return {
        "symbol": "QQQ",
        "entry": 1.5,
        "entry_at": "2026-12-16T10:00:02-05:00",
        "exit": exit_price,
        "exit_at": f"2026-12-16T10:{minute:02d}:02-05:00",
        "plan": start_plan(1.5, targets=premium_targets(), policy="risk30"),
        **extra,
    }


def _shadow(*trades):
    state = {"trades": [dict(t, etf_shadow=True) for t in trades]}
    return etf_review(state)["groups"]["first_shadow"]


def test_only_delivered_entries_and_new_shadow_books_count_across_restarts():
    public = _trade(entry_rule="etf_531_v1")
    shadow = _trade(1, etf_shadow=True)
    state = {
        "trades": [
            _trade(),
            public,
            _trade(opening_shadow=True),
            dict(shadow, opening_shadow=True),
            dict(shadow, symbol="GLD"),
        ],
        "trend": {
            "trades": [
                _trade(),
                public,
                public,
                shadow,
                public,
                public,
                public,
                dict(public, symbol="NVDA"),
                dict(public, missed_entry=True),
                dict(shadow, proxy=True),
                dict(public, opening_shadow=True),
            ],
            "receipts": {
                "entry0": 12,
                "entry1": "deleted",
                "entry2": True,
                "entry4": 57,
                "entry6": "999",
                "entry7": 32,
                "entry8": 41,
                "entry10": 82,
            },
        },
    }
    before = deepcopy(state)
    review = etf_review(state)
    assert state == before
    assert json.loads(json.dumps(review, allow_nan=False)) == etf_review(state)
    assert review["auto_switch"] is False
    assert {k: v["samples"] for k, v in review["groups"].items()} == {
        "etf_531_v1": 1,
        "first_shadow": 1,
        "trend_shadow": 1,
    }
    assert review["groups"]["etf_531_v1"]["up_pct"] == 100
    assert review["groups"]["trend_shadow"]["up_pct"] == 0


def test_add_and_partial_tp_can_be_net_positive_while_exit_bid_is_below_entry_ask():
    trade = _trade(1.4)
    trade["plan"].update(
        added=True,
        added_qty=1,
        remaining=0,
        exit_qty=2,
        events=[
            {"qty": 1, "price": 1.65, "action": "ADD"},
            {"qty": 1, "price": 2, "action": "TP1"},
        ],
    )
    result = _shadow(trade)
    assert result["mean_change_pct"] == -6.67 and result["up_pct"] == 0
    # Bought 300 + 165, sold 200 + 280. Four orders and two SEC charges.
    assert result["fees_usd"] == 4.62
    assert result["net_usd"] == 10.38
    assert result["max_drawdown_usd"] == 0


def test_drawdown_uses_exit_order_and_nets_simultaneous_exits_together():
    winning = _trade(2, symbol="SPY")
    losing = _trade(1, minute=15)
    result = _shadow(losing, winning, _trade(2, minute=20))
    assert result["up_pct"] == 66.67
    assert result["net_usd"] == 92.17
    assert result["max_drawdown_usd"] == 102.61
    assert [x["net_usd"] for x in result["changes_usd"]] == [97.39, -102.61, 97.39]
    together = _shadow(_trade(1), winning)
    assert together["max_drawdown_usd"] == 5.22
    assert len(together["changes_usd"]) == 1


def test_unpriced_samples_do_not_become_zero_returns_or_complete_day_totals():
    result = _shadow(_trade(1.5), _trade(2, unpriced=True), _trade(None), _trade(float("nan")))
    assert result["samples"] == 4 and result["missing_quotes"] == 3
    assert result["priced"] == result["settled"] == 1
    assert result["up_pct"] == result["mean_change_pct"] == 0
    assert result["net_usd"] is result["fees_usd"] is result["max_drawdown_usd"] is None
    assert result["changes_usd"][0]["net_usd"] == -2.61
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize(
    "invalid",
    [
        {"plan": None},
        {"exit_at": None},
        {"exit_at": "invalid"},
        {"plan": {"qty": 1, "remaining": 2, "exit_qty": 0, "events": []}},
        {
            "plan": {
                "qty": 1,
                "remaining": 2,
                "exit_qty": 0,
                "events": [{"qty": 1, "action": "ADD"}],
            }
        },
    ],
)
def test_incomplete_plan_still_allows_quote_comparison(invalid):
    result = _shadow(_trade(**invalid))
    assert result["priced"] == 1 and result["up_pct"] == 100
    assert result["settled"] == 0 and result["net_usd"] is None


def test_empty_day_has_no_manufactured_return():
    for group in etf_review({})["groups"].values():
        assert group["samples"] == 0
        assert group["up_pct"] is group["mean_change_pct"] is group["net_usd"] is None
