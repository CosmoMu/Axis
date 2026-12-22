"""Pure ledger checks on synthetic broker rows. Never connects to OpenD."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from app.db.models import PersonalOrder
from app.integrations.moomoo_personal_execution import BrokerFill, BrokerOrder, BrokerPosition
from app.services import flow_execution as flow
from app.services.personal_execution import PersonalExecutionError

NOW = datetime(2026, 10, 7, 16, 0, tzinfo=UTC)
CODE = "US.TEST261218C100000"
OTHER = "US.OTHER261218C100000"


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    monkeypatch.setattr(flow, "utc_now", lambda: NOW)


def holding(qty):
    return BrokerPosition(CODE, qty, qty, D("1.10"), D("1.50"), None)


def execution(purpose="FLOW_ENTRY", *, minutes_ago=10, prices=("1.00", "1.10"), requested=None):
    """Prices are individual executions, one contract each."""
    side = "BUY" if purpose in {"FLOW_ENTRY", "FLOW_ADD"} else "SELL"
    key = f"key-{purpose}"
    limit = D("1.20" if side == "BUY" else "1.30")
    qty = requested or len(prices)
    done = len(prices)
    status = "FILLED" if done == qty else "CANCELLED"
    at = NOW - timedelta(minutes=minutes_ago)
    oid = f"order-{purpose}"
    avg = sum(D(x) for x in prices) / done if done else None
    row = PersonalOrder(
        account_ref="acct_offline",
        guild_id=1,
        broker_contract_code=CODE,
        contract_key="test-chain",
        idempotency_key=key,
        broker_order_id=oid,
        purpose=purpose,
        side=side,
        limit_price=limit,
        axis_owned=True,
        quantity=qty,
        filled_quantity=done,
        average_fill_price=avg,
        status=status,
        execution_mode="LIVE",
        broker_environment="REAL",
        created_at=at,
        submitted_at=at,
    )
    remote = BrokerOrder(
        oid,
        CODE,
        side,
        qty,
        done,
        limit,
        avg,
        status,
        f"AXIS-{purpose}-{key[:12]}",
        at + timedelta(seconds=20),
    )
    fills = [
        BrokerFill(f"{purpose}-{i}", oid, CODE, side, 1, D(price), at + timedelta(seconds=i + 1))
        for i, price in enumerate(prices)
    ]
    return row, remote, fills


def test_filled_chain_sums_actual_debits_preserving_remaining_inventory():
    entry = execution()
    add = execution("FLOW_ADD", minutes_ago=8, prices=("1.14",))
    tp = execution("FLOW_TP1", minutes_ago=5, prices=("1.55",))
    rows, orders, groups = zip(tp, entry, add, strict=True)
    fills = [f for group in groups for f in reversed(group)]
    unrelated = replace(fills[0], contract_code=OTHER, broker_order_id="other")
    before = replace(fills[0], broker_order_id="manual-old", executed_at=NOW - timedelta(days=1))
    assert flow._owned_quantity(rows, orders, [unrelated, before, *fills], CODE, holding(2)) == (
        2,
        D("324"),
    )


def test_cancel_after_partial_fill_counts_only_executions_not_requested_size():
    row, order, fills = execution(requested=5)
    assert flow._owned_quantity([row], [order], fills, CODE, holding(2)) == (2, D("210"))
    with pytest.raises(PersonalExecutionError, match="FLOW_POSITION_MISMATCH"):
        flow._owned_quantity([row], [order], fills, CODE, holding(5))


def test_rounded_broker_average_does_not_change_actual_cost():
    row, order, fills = execution(prices=("1.00", "1.00", "1.01"))
    order = replace(order, average_fill_price=D("1.003"))
    assert flow._owned_quantity([row], [order], fills, CODE, holding(3)) == (3, D("301"))


@pytest.mark.parametrize(
    "extra", ["manual_add", "manual_roundtrip", "unknown_order", "same_id_other_code"]
)
def test_same_contract_other_activity_is_never_mistaken_for_owned_quantity(extra):
    row, order, fills = execution()
    manual = replace(fills[0], broker_order_id="other", broker_fill_id="manual", executed_at=NOW)
    if extra == "manual_roundtrip":
        fills += [replace(manual, side="SELL", broker_fill_id="sale"), manual]
    elif extra == "unknown_order":
        fills.append(replace(manual, broker_order_id=None))
    elif extra == "same_id_other_code":
        fills.append(replace(manual, broker_order_id=order.broker_order_id, contract_code=OTHER))
    else:
        fills.append(manual)
    with pytest.raises(PersonalExecutionError, match="FLOW_EXTERNAL_ACTIVITY"):
        flow._owned_quantity([row], [order], fills, CODE, holding(2))


@pytest.mark.parametrize(
    "problem",
    [
        "live_partial",
        "no_fill",
        "duplicate",
        "missing_trade",
        "wrong_side",
        "wrong_tag",
        "wrong_average",
        "limit_breach",
        "missing_order",
        "duplicate_order",
        "broker_only",
        "future",
        "naive",
        "prior",
        "mismatched_position",
        "reserved",
        "wrong_chain_side",
        "non_flow",
        "invalid_price",
        "stale_db_qty",
        "partial_cancel_no_entry",
    ],
)
def test_bad_provenance_and_inconsistent_totals_block_management(problem):
    row, order, fills = execution()
    pos = holding(2)
    orders = [order]
    if problem == "live_partial":
        row.status = "PARTIALLY_FILLED"
        row.quantity = 3
        orders = [replace(order, status=row.status, quantity=3)]
    elif problem == "no_fill":
        fills = []
    elif problem == "duplicate":
        fills[1] = fills[0]
    elif problem == "missing_trade":
        fills.pop()
    elif problem == "wrong_side":
        fills[0] = replace(fills[0], side="SELL")
    elif problem == "wrong_tag":
        orders = [replace(order, remark="AXIS-ENTRY-different")]
    elif problem == "wrong_average":
        orders = [replace(order, average_fill_price=D("1.19"))]
    elif problem == "limit_breach":
        fills[0] = replace(fills[0], fill_price=D("1.21"))
        orders = [replace(order, average_fill_price=D("1.155"))]
    elif problem == "missing_order":
        orders = []
    elif problem == "duplicate_order":
        orders = [order, order]
    elif problem == "broker_only":
        row.status = "SUBMITTED"
    elif problem == "future":
        fills[0] = replace(fills[0], executed_at=NOW + timedelta(seconds=1))
    elif problem == "naive":
        fills[0] = replace(fills[0], executed_at=NOW.replace(tzinfo=None))
    elif problem == "prior":
        fills[0] = replace(fills[0], executed_at=row.created_at - timedelta(seconds=1))
    elif problem == "mismatched_position":
        pos = replace(pos, contract_code=OTHER)
    elif problem == "reserved":
        pos = replace(pos, sellable_quantity=1)
    elif problem == "wrong_chain_side":
        row.purpose = "FLOW_TP1"
    elif problem == "non_flow":
        row.purpose = "ENTRY"
    elif problem == "invalid_price":
        fills[0] = replace(fills[0], fill_price=D("NaN"))
    elif problem == "stale_db_qty":
        row.filled_quantity = 1
    elif problem == "partial_cancel_no_entry":
        row, remote, fills = execution(requested=2, prices=())
        orders = [remote]
    with pytest.raises(PersonalExecutionError):
        flow._owned_quantity([row], orders, fills, CODE, pos)


@pytest.mark.parametrize("problem", ["sell_before_buy", "reopen", "late_buy", "sell_below_limit"])
def test_receipts_must_form_a_continuous_long_position(problem):
    entry = execution()
    tp_qty = 2 if problem == "reopen" else 1
    tp = execution(
        "FLOW_TP1",
        minutes_ago=11 if problem == "sell_before_buy" else 5,
        prices=("1.20" if problem == "sell_below_limit" else "1.50",) * tp_qty,
    )
    chain = [entry, tp]
    qty = 2 - tp_qty
    if problem in {"reopen", "late_buy"}:
        chain.append(execution("FLOW_ADD", minutes_ago=3, prices=("1.15",)))
        qty += 1
    rows, orders, groups = zip(*chain, strict=True)
    with pytest.raises(PersonalExecutionError):
        flow._owned_quantity(rows, orders, sum(groups, []), CODE, holding(qty))
