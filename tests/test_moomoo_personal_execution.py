from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest

from app.domain.personal_execution import PersonalBrokerEnvironment, PersonalExecutionMode
from app.integrations.moomoo_personal_execution import (
    MoomooPersonalBroker,
    PersonalBrokerError,
    mask_account_id,
)
from app.services.paper_reconciliation import PaperReconciler


def test_account_identifier_is_one_way_masked() -> None:
    masked = mask_account_id("123456789")
    assert masked.startswith("acct_")
    assert "123456789" not in masked
    assert masked == mask_account_id("123456789")


@pytest.mark.asyncio
async def test_dry_run_adapter_refuses_every_write_before_sdk_call() -> None:
    broker = MoomooPersonalBroker(
        host="127.0.0.1",
        port=11111,
        environment=PersonalBrokerEnvironment.SIMULATE,
        execution_mode=PersonalExecutionMode.DRY_RUN,
    )
    with pytest.raises(PersonalBrokerError, match="BROKER_WRITE_BLOCKED_DRY_RUN"):
        await broker.place_limit_order(
            contract_code="US.SPY260904C650000",
            side="BUY",
            quantity=1,
            limit_price=Decimal("1.00"),
            purpose="ENTRY",
            idempotency_key="test",
        )
    with pytest.raises(PersonalBrokerError, match="BROKER_WRITE_BLOCKED_DRY_RUN"):
        await broker.cancel_order("test-order")


PAPER = dict(
    acc_id=101,
    trd_env="SIMULATE",
    security_firm="N/A",
    acc_status="ACTIVE",
    acc_role="NORMAL",
    trdmarket_auth=["US"],
)
REAL = dict(PAPER, trd_env="REAL", security_firm="FUTUCA", acc_id=202)
ORDER = dict(
    code="US.FAKE261224C100000",
    trd_side="BUY",
    order_id="id",
    qty=2.0,
    dealt_qty=1.0,
    dealt_avg_price=1.92,
    price=1.95,
    order_status="CANCELLED_PART",
    updated_time="2026-12-22 09:35:00",
)
POSITION = dict(code=ORDER["code"], qty=1.0, can_sell_qty=1.0, average_cost=1.93)
FUNDS = dict(currency="USD", total_assets=1500, cash=500, power=1000)


@pytest.fixture()
def setup_adapter(monkeypatch):
    def create(*, real=False):
        broker = MoomooPersonalBroker(
            host="mock",
            port=1,
            environment=PersonalBrokerEnvironment.REAL
            if real
            else PersonalBrokerEnvironment.SIMULATE,
            execution_mode=PersonalExecutionMode.DRY_RUN,
            account_id="202" if real else "101",
            security_firm="FUTUCA",
        )
        sdk = dict(
            RET_OK=0,
            Currency=SimpleNamespace(USD="USD"),
            TrdEnv=SimpleNamespace(REAL="REAL", SIMULATE="SIMULATE"),
        )
        ctx = Mock()
        ctx.get_acc_list.return_value = (0, pd.DataFrame([PAPER, REAL]))
        ctx.accinfo_query.return_value = (0, pd.DataFrame([FUNDS]))
        ctx.order_list_query.return_value = (0, pd.DataFrame(columns=ORDER))
        ctx.position_list_query.return_value = (0, pd.DataFrame(columns=POSITION))
        monkeypatch.setattr(broker, "_sdk", lambda: sdk)
        monkeypatch.setattr(broker, "_trade_context", lambda _: ctx)
        return broker, ctx

    return create


@pytest.mark.asyncio
async def test_simulation_same_context_partial_cancel_and_repeated_read(setup_adapter):
    broker, ctx = setup_adapter()
    tracker = PaperReconciler()
    first = await tracker.sample(broker, context=ctx)
    assert first.baseline and not first.positions and not first.orders
    ctx.order_list_query.return_value = (
        0,
        pd.DataFrame([dict(ORDER, order_status="CANCELLING_PART")]),
    )
    ctx.position_list_query.return_value = (0, pd.DataFrame([POSITION]))
    partial = await tracker.sample(broker, context=ctx)
    assert partial.orders[0].status == "PARTIALLY_FILLED"
    assert partial.changes[0].notional == Decimal("1.92")
    assert partial.positions[0].average_cost == Decimal("1.93")
    ctx.order_list_query.return_value = (0, pd.DataFrame([ORDER]))
    cancelled = await tracker.sample(broker, context=ctx)
    assert cancelled.orders[0].status == "CANCELLED"
    assert cancelled.orders[0].filled_quantity == 1 and not cancelled.changes
    for method in (ctx.accinfo_query, ctx.order_list_query, ctx.position_list_query):
        assert method.call_count == 3
        for call in method.call_args_list:
            assert call.kwargs["acc_id"] == 101 and call.kwargs["refresh_cache"]
            assert call.kwargs["trd_env"] == "SIMULATE"
    assert ctx.accinfo_query.call_args.kwargs["currency"] == "USD"
    ctx.close.assert_not_called()
    with pytest.raises(PersonalBrokerError, match="INDIVIDUAL_FILLS_UNAVAILABLE"):
        await broker.read_fills()
    ctx.deal_list_query.assert_not_called()
    ctx.place_order.assert_not_called()
    ctx.modify_order.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("real", [False, True])
@pytest.mark.parametrize(
    "patch",
    [
        dict(acc_status="DISABLED"),
        dict(acc_role="MASTER"),
        dict(acc_id=303),
        dict(security_firm="FUTUINC"),
        dict(trdmarket_auth=["HK"]),
        dict(trd_env="OTHER"),
    ],
)
async def test_revalidates_account_and_firm_after_initial_success(setup_adapter, real, patch):
    broker, ctx = setup_adapter(real=real)
    await broker.read_account()
    ctx.get_acc_list.return_value = (0, pd.DataFrame([dict(REAL if real else PAPER, **patch)]))
    with pytest.raises(PersonalBrokerError, match="ACCOUNT_UNAVAILABLE"):
        await broker.read_account()
    assert ctx.get_acc_list.call_count == 2
    assert ctx.accinfo_query.call_count == 1


@pytest.mark.asyncio
async def test_unpinned_simulator_cannot_silently_follow_account_switch(setup_adapter):
    broker, ctx = setup_adapter()
    broker.account_id = None
    await broker.read_account()
    ctx.get_acc_list.return_value = (0, pd.DataFrame([dict(PAPER, acc_id=303)]))
    with pytest.raises(PersonalBrokerError, match="ACCOUNT_CHANGED"):
        await broker.read_account()


@pytest.mark.asyncio
async def test_simulator_unknown_currency_never_uses_unlabelled_funds(setup_adapter):
    broker, ctx = setup_adapter()
    ctx.accinfo_query.return_value = (0, pd.DataFrame([dict(FUNDS, currency="N/A")]))
    account = await broker.read_account()
    assert account.equity is None and account.buying_power is None and account.cash is None
    ctx.accinfo_query.return_value = (
        0,
        pd.DataFrame(
            [dict(FUNDS, currency="N/A", usd_assets="123", usd_net_cash_power="45", us_cash="6")]
        ),
    )
    account = await broker.read_account()
    assert (account.equity, account.buying_power, account.cash) == (123, 45, 6)
    ctx.accinfo_query.return_value = (0, pd.DataFrame([dict(FUNDS, currency="CAD")]))
    with pytest.raises(PersonalBrokerError, match="CURRENCY_NOT_USD"):
        await broker.read_account()


@pytest.mark.asyncio
async def test_real_requires_pinned_firm_and_id_usd_and_original_fills(setup_adapter):
    broker, ctx = setup_adapter(real=True)
    with pytest.raises(PersonalBrokerError, match="REQUIRES_SIMULATE_DRY_RUN"):
        broker.paper_snapshot(ctx)
    ctx.get_acc_list.assert_not_called()
    ctx.deal_list_query.return_value = (-1, "unsupported")
    with pytest.raises(PersonalBrokerError, match="FILL_LIST_FAILED"):
        await broker.read_fills()
    ctx.deal_list_query.assert_called_once_with(trd_env="REAL", acc_id=202, refresh_cache=True)
    ctx.order_list_query.assert_not_called()
    ctx.accinfo_query.return_value = (
        0,
        pd.DataFrame([dict(FUNDS, currency="N/A", usd_assets=300)]),
    )
    with pytest.raises(PersonalBrokerError, match="CURRENCY_NOT_USD"):
        await broker.read_account()
    for key in ("security_firm", "account_id"):
        broker, ctx = setup_adapter(real=True)
        setattr(broker, key, None)
        with pytest.raises(PersonalBrokerError, match="REAL_ACCOUNT_AND_FIRM_REQUIRED"):
            await broker.read_account()
        ctx.accinfo_query.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("column", "value", "error"),
    [
        ("dealt_qty", 0.5, "PAPER_INVALID_QUANTITY"),
        ("dealt_qty", float("nan"), "PAPER_INVALID_QUANTITY"),
        ("order_status", "FILL_CANCELLED", "PAPER_FILL_REVERSED"),
        ("order_id", None, "PAPER_MISSING_ORDER_ID"),
        ("dealt_avg_price", "N/A", "PAPER_INVALID_AVERAGE"),
    ],
)
async def test_malformed_simulator_orders_do_not_look_like_empty_history(
    setup_adapter, column, value, error
):
    broker, ctx = setup_adapter()
    ctx.order_list_query.return_value = (0, pd.DataFrame([{**ORDER, column: value}]))
    with pytest.raises(PersonalBrokerError, match=error):
        await PaperReconciler().sample(broker)
    ctx.close.assert_called_once()


@pytest.mark.asyncio
async def test_missing_frame_and_short_or_incomplete_positions_block(setup_adapter):
    broker, ctx = setup_adapter()
    ctx.order_list_query.return_value = (0, None)
    with pytest.raises(PersonalBrokerError, match="PAPER_INCOMPLETE_RESPONSE"):
        await PaperReconciler().sample(broker)
    ctx.order_list_query.return_value = (0, pd.DataFrame(columns=ORDER))
    for bad in (dict(POSITION, position_side="SHORT"), dict(POSITION, average_cost=None)):
        ctx.position_list_query.return_value = (0, pd.DataFrame([bad]))
        with pytest.raises(PersonalBrokerError, match="PAPER_(SHORT|INVALID)_POSITION"):
            await PaperReconciler().sample(broker)


@pytest.mark.asyncio
async def test_live_flags_do_not_authorize_simulator_adapter_writes(setup_adapter):
    broker, ctx = setup_adapter()
    broker.execution_mode = PersonalExecutionMode.LIVE
    broker.live_write_validated = True
    with pytest.raises(PersonalBrokerError, match="BLOCKED_ENVIRONMENT"):
        await broker.cancel_order("test")
    with pytest.raises(PersonalBrokerError, match="BLOCKED_ENVIRONMENT"):
        await broker.place_limit_order(
            contract_code="TEST",
            side="BUY",
            quantity=1,
            limit_price=Decimal("1"),
            purpose="TEST",
            idempotency_key="test",
        )
    ctx.get_acc_list.assert_not_called()
    ctx.place_order.assert_not_called()
    ctx.modify_order.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "filled", "expected"),
    [
        ("CANCELLING_ALL", 0, "SUBMITTED"),
        ("CANCELLING_PART", 1, "PARTIALLY_FILLED"),
        ("CANCELLED_PART", 1, "CANCELLED"),
        ("CANCELLED_ALL", 0, "CANCELLED"),
        ("FILLED_ALL", 2, "FILLED"),
    ],
)
async def test_real_pending_cancellations_keep_order_reservations(
    setup_adapter, status, filled, expected
):
    broker, ctx = setup_adapter(real=True)
    row = dict(
        ORDER,
        trd_side="SELL",
        order_status=status,
        dealt_qty=filled,
        dealt_avg_price=1.92 if filled else 0,
    )
    ctx.order_list_query.return_value = (0, pd.DataFrame([row]))
    (order,) = await broker.read_orders()
    assert order.status == expected and order.filled_quantity == filled
    assert order.quantity == 2 and order.side == "SELL"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field",
    [
        dict(order_status="FILL_CANCELLED"),
        dict(order_status="CANCEL_REQUESTED"),
        dict(order_status="TIMEOUT"),
        dict(order_status="CANCELLING_ALL"),
        dict(order_status="CANCELLED_ALL"),
        dict(order_status="CANCELLED_PART", dealt_qty=0, dealt_avg_price=0),
        dict(order_id="N/A"),
        dict(dealt_qty=None),
        dict(updated_time=None),
        dict(dealt_avg_price=None),
    ],
)
async def test_real_unknown_or_inconsistent_order_cannot_release_inventory(setup_adapter, field):
    broker, ctx = setup_adapter(real=True)
    ctx.order_list_query.return_value = (0, pd.DataFrame([{**ORDER, **field}]))
    with pytest.raises(PersonalBrokerError, match="MOOMOO_"):
        await broker.read_orders()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid",
    [
        dict(qty=-1),
        dict(qty=None),
        dict(qty=1.5),
        dict(qty=float("NaN")),
        dict(code=""),
        dict(code="N/A"),
        dict(can_sell_qty=None),
        dict(can_sell_qty=2),
        dict(position_side="SHORT"),
        dict(average_cost=0, cost_price_valid=False, cost_price=1),
        dict(average_cost=float("nan")),
    ],
)
async def test_real_invalid_holding_never_reported_as_flat(setup_adapter, invalid):
    broker, ctx = setup_adapter(real=True)
    frame = pd.DataFrame([dict(POSITION, code="US.SECOND"), {**POSITION, **invalid}])
    ctx.position_list_query.return_value = (0, frame)
    with pytest.raises(PersonalBrokerError, match="MOOMOO_"):
        await broker.read_positions()


@pytest.mark.asyncio
async def test_real_cost_fallback_and_flat_positions_are_explicit(setup_adapter):
    broker, ctx = setup_adapter(real=True)
    assert await broker.read_positions() == ()
    rows = [
        dict(POSITION, average_cost="N/A", cost_price_valid=True, cost_price=1.84, can_sell_qty=0),
        dict(POSITION, code="US.FLAT", qty=0, can_sell_qty=0, average_cost=None),
    ]
    ctx.position_list_query.return_value = (0, pd.DataFrame(rows))
    (opened,) = await broker.read_positions()
    assert opened.average_cost == Decimal("1.84")
    assert opened.quantity == 1 and opened.sellable_quantity == 0
    ctx.position_list_query.return_value = (0, pd.DataFrame([POSITION, POSITION]))
    with pytest.raises(PersonalBrokerError, match="INVALID_POSITION"):
        await broker.read_positions()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query", "method"),
    [
        ("position_list_query", "read_positions"),
        ("order_list_query", "read_orders"),
        ("deal_list_query", "read_fills"),
    ],
)
async def test_real_missing_api_response_is_not_an_empty_list(setup_adapter, query, method):
    broker, ctx = setup_adapter(real=True)
    for frame in (None, pd.DataFrame(), pd.DataFrame([{"code": "US.TEST"}])):
        getattr(ctx, query).return_value = (0, frame)
        with pytest.raises(PersonalBrokerError, match="MOOMOO_INCOMPLETE_RESPONSE"):
            await getattr(broker, method)()


@pytest.mark.asyncio
async def test_real_reversed_or_duplicate_execution_fails_closed(setup_adapter):
    broker, ctx = setup_adapter(real=True)
    row = dict(
        code=ORDER["code"],
        deal_id="exec1",
        order_id="id",
        price=1.92,
        qty=1.0,
        create_time=ORDER["updated_time"],
        trd_side="BUY",
        status="OK",
    )
    ctx.deal_list_query.return_value = (0, pd.DataFrame([row]))
    (fill,) = await broker.read_fills()
    assert fill.broker_fill_id == "exec1" and fill.fill_price == Decimal("1.92")
    for invalid in (
        [row, row],
        [dict(row, status="CANCELLED")],
        [dict(row, status="CHANGED")],
        [dict(row, price=0)],
    ):
        ctx.deal_list_query.return_value = (0, pd.DataFrame(invalid))
        with pytest.raises(PersonalBrokerError, match="MOOMOO_INVALID_FILL"):
            await broker.read_fills()


def test_sync_write_boundary_rejects_live_mode_on_simulator(setup_adapter):
    broker, ctx = setup_adapter()
    broker.execution_mode = PersonalExecutionMode.LIVE
    broker.live_write_validated = True
    with pytest.raises(PersonalBrokerError, match="BLOCKED_ENVIRONMENT"):
        broker._place_limit_order_sync("TEST", "BUY", 1, Decimal("1"), "TEST", "test")
    with pytest.raises(PersonalBrokerError, match="BLOCKED_ENVIRONMENT"):
        broker._cancel_order_sync("test")
    ctx.get_acc_list.assert_not_called()
    ctx.place_order.assert_not_called()
    ctx.modify_order.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cash,power,expected",
    [(310, 280, (310, 280)), (-1, 500, (0, 500)), (300, -1, (300, 0)), (None, None, (None, None))],
)
async def test_real_usd_cash_never_uses_other_currencies_or_margin(
    setup_adapter, cash, power, expected
):
    broker, ctx = setup_adapter(real=True)
    ctx.accinfo_query.return_value = (
        0,
        pd.DataFrame([dict(FUNDS, us_cash=cash, usd_net_cash_power=power, power=9000, cash=10000)]),
    )
    account = await broker.read_account()
    assert (account.cash, account.buying_power) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("maximum", [0, 2, "N/A", -1, 1.5])
async def test_contract_cash_capacity_no_margin_no_writes(setup_adapter, maximum):
    broker, ctx = setup_adapter(real=True)
    broker._sdk()["OrderType"] = SimpleNamespace(NORMAL="NORMAL")
    ctx.acctradinginfo_query.return_value = (
        0,
        pd.DataFrame([dict(max_cash_buy=maximum, max_cash_and_margin_buy=200)]),
    )
    if maximum in (0, 2):
        assert await broker.max_cash_buy(ORDER["code"], Decimal("1.06")) == maximum
    else:
        with pytest.raises(PersonalBrokerError, match="FLOW_CASH_CHECK_UNAVAILABLE"):
            await broker.max_cash_buy(ORDER["code"], Decimal("1.06"))
    ctx.acctradinginfo_query.assert_called_once_with(
        order_type="NORMAL", trd_env="REAL", code=ORDER["code"], price=1.06, acc_id=202
    )
    ctx.place_order.assert_not_called()
    ctx.modify_order.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["please unlock trade", "交易未解锁", "交易已鎖定"])
async def test_broker_trade_lock_does_not_leak_error(setup_adapter, reason):
    broker, ctx = setup_adapter(real=True)
    broker._sdk()["OrderType"] = SimpleNamespace(NORMAL="NORMAL")
    broker._sdk()["TrdSide"] = SimpleNamespace(SELL="SELL")
    broker.execution_mode = PersonalExecutionMode.LIVE
    broker.live_write_validated = True
    ctx.place_order.return_value = (-1, reason + " private details")
    with pytest.raises(PersonalBrokerError, match="^FLOW_BROKER_LOCKED$"):
        await broker.place_limit_order(
            contract_code=ORDER["code"],
            side="SELL",
            quantity=1,
            limit_price=Decimal("1.06"),
            purpose="FLOW_EXIT",
            idempotency_key="offline",
        )


@pytest.mark.asyncio
async def test_broker_insufficient_funds_response_not_leaked(setup_adapter):
    broker, ctx = setup_adapter(real=True)
    broker._sdk()["OrderType"] = SimpleNamespace(NORMAL="NORMAL")
    broker._sdk()["TrdSide"] = SimpleNamespace(BUY="BUY")
    broker.execution_mode = PersonalExecutionMode.LIVE
    broker.live_write_validated = True
    ctx.place_order.return_value = (-1, "insufficient funds private-details")
    with pytest.raises(PersonalBrokerError, match="^FLOW_BROKER_FUNDS_REJECTED$"):
        await broker.place_limit_order(
            contract_code=ORDER["code"],
            side="BUY",
            quantity=1,
            limit_price=Decimal("1.06"),
            purpose="FLOW_ENTRY",
            idempotency_key="offline",
        )
    ctx.order_list_query.return_value = (
        0,
        pd.DataFrame(
            [
                dict(
                    ORDER,
                    order_status="SUBMIT_FAILED",
                    dealt_qty=0,
                    dealt_avg_price=0,
                    last_err_msg="购买力不足 private-details",
                )
            ]
        ),
    )
    (order,) = await broker.read_orders()
    assert order.funds_rejected and "private-details" not in repr(order)


@pytest.mark.asyncio
async def test_foreground_sees_manual_shorts_legs_and_fractional_stock_as_read_only(setup_adapter):
    broker, ctx = setup_adapter(real=True)
    broker.flow_only = True
    ctx.position_list_query.return_value = (
        0,
        pd.DataFrame(
            [
                dict(POSITION, code="US.ONE", qty=-2, can_sell_qty=-2, position_side="SHORT"),
                dict(POSITION, code="US.TWO", qty=0.5, can_sell_qty=0.5, position_side="LONG"),
                dict(POSITION, code="US.THREE", position_type="LEG"),
                dict(POSITION, code="US.FOUR", position_side="LONG"),
            ]
        ),
    )
    positions = await broker.read_positions()
    assert [p.quantity for p in positions] == [-2, Decimal("0.5"), 1, 1]
    assert all(p.inventory_only and p.sellable_quantity == 0 for p in positions[:3])
    assert not positions[-1].inventory_only
    assert ctx.position_list_query.call_args.kwargs["show_option_strategy_view"] is False
