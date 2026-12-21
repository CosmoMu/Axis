"""Regression checks on the equity MTF replay clock, contract lock and accounting."""

from dataclasses import replace

import pytest

from scripts.flow_equity_mtf_replay import first_print, replay, summary
from tests.test_flow_etf import MIN, OPEN, series

DUE = OPEN + 72 * MIN
CODE = "US.NVDA261218C102000"
KEY = f"{CODE}-{OPEN.date()}.json"


def prices(values):
    # Index 0 is the minute *following* the confirmation, labelled with its end.
    return {(DUE + (i + 1) * MIN).strftime("%Y-%m-%d %H:%M:%S"): v for i, v in values.items()}


@pytest.mark.parametrize("invalid", [None, False, -1, float("inf"), [], [2, 4, 1, 3, 0]])
def test_exact_minute_only(invalid):
    tape = prices({-1: 0.7, 0: invalid, 1: [1.2, 8, 0.1, 7.5, 100]})
    assert first_print(tape, DUE) is None
    assert first_print(tape, DUE + MIN) == 1.2


def test_stock_gains_do_not_imply_option_wins_and_never_use_trigger_price():
    tape = {KEY: prices({-1: 0.51, 0: 1.51, 1: 1.5, 2: 1.0})}
    rows = series(110)
    (event,) = replay("NVDA", rows, tape)
    assert event["due"] == DUE.isoformat()
    assert event["selection_price"] == 1.51
    assert event["entry_at"] == (DUE + MIN).isoformat()
    assert event["entry"] == 1.5 and event["qty"] == 2
    assert rows[73].close > rows[72].close
    assert event["reason"] == "PREMIUM_SL" and event["net"] == -102.61
    assert event["stress"] == -107.61
    for symbol in ("SPY", "QQQ", "GLD"):
        assert not replay(symbol, rows, tape)


@pytest.mark.parametrize("entry,reason", [(None, "no_entry_print"), (6.0, "entry_outside_budget")])
def test_never_reselect_a_better_contract_from_future_prints(entry, reason):
    tape = {
        KEY: prices({0: 1.5, 1: entry, 2: 3.0}),
        KEY.replace("102000", "102500"): prices({0: 1.5, 1: 1.5, 2: 1.0}),
    }
    (event,) = replay("NVDA", series(110), tape)
    assert event["choices"] == 2 and event["code"] == CODE
    assert event["status"] == reason and "entry" not in event


def test_stop_during_selection_cancels_delayed_entry():
    rows = series(110)
    rows[72] = replace(rows[72], low=100)
    (event,) = replay("NVDA", rows, {KEY: prices({0: 1.5, 1: 1.5})})
    assert event["status"] == "invalid_before_entry" and "entry" not in event


def test_gap_blocks_ticker_for_rest_of_session_and_is_never_a_loss():
    rows = series(110)
    bar = rows[99]
    rows[99] = replace(bar, volume=2200, high=bar.high + 0.22, close=bar.close + 0.20)
    assert len(replay("NVDA", rows, {})) == 2
    events = replay("NVDA", rows, {KEY: prices({0: 1.5, 1: 1.5, 3: 1.0})})
    (event,) = events
    assert event["status"] == "path_gap" and "net" not in event
    assert event["missing_at"] == (DUE + 2 * MIN).isoformat()
    result = summary(events)
    assert result["entered"] == 1 and result["complete"] == 0
    assert result["net"]["win_pct"] is None and result["net"]["usd"] is None


def test_dynamic_review_starts_at_confirmation_and_can_extend():
    tape = {KEY: prices({i: 1.5 for i in range(16)})}
    (event,) = replay("NVDA", series(110), tape)
    assert event["reason"] == "HOLD_WEAK"
    assert event["exit_at"] == (DUE + 15 * MIN).isoformat()
    tape[KEY].update(prices({15: 1.51, 16: 1.50}))
    (event,) = replay("NVDA", series(110), tape)
    assert event["exit_at"] == (DUE + 16 * MIN).isoformat()


def test_cashflows_include_partial_exits_and_only_complete_trades_count():
    tape = {KEY: prices({0: 1.5, 1: 1.5, 2: 1.81, 3: 1.5})}
    (event,) = replay("NVDA", series(110), tape)
    assert event["events"][0]["action"] == "TP1" and event["reason"] == "TRAIL_SL"
    assert event["gross"] == 31 and event["net"] == 27.68
    result = summary([event, {"status": "no_contract_day"}, {"status": "failed_confirmation"}])
    assert (result["warnings"], result["confirmed"], result["complete"]) == (3, 2, 1)
    assert result["coverage_pct"] == 50 and result["net"]["win_pct"] == 100
