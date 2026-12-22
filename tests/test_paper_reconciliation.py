from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.domain.personal_execution import PersonalBrokerEnvironment, PersonalExecutionMode
from app.integrations.moomoo_personal_execution import (
    BrokerAccount,
    BrokerOrder,
    BrokerPosition,
    PersonalBrokerError,
)
from app.services.paper_reconciliation import PaperChange, PaperReconciler
from scripts import verify_personal_execution as verify_script

NOW = datetime(2026, 12, 22, 15, tzinfo=UTC)
CODE = "US.FAKE261224C100000"
ACCOUNT = BrokerAccount("paper", Decimal("1000"), None, None, NOW)
BUY = BrokerOrder(
    "buy", CODE, "BUY", 4, 1, Decimal("2"), Decimal("1.50"), "PARTIALLY_FILLED", None, NOW
)
SELL = replace(BUY, broker_order_id="sell", side="SELL", quantity=1, status="FILLED")


def position(qty):
    # Include fees in the reported cost. Gross execution value must come from the order.
    return BrokerPosition(CODE, qty, qty, Decimal("1.51"), None, None)


@pytest.fixture
def broker():
    return SimpleNamespace(
        environment=PersonalBrokerEnvironment.SIMULATE,
        execution_mode=PersonalExecutionMode.DRY_RUN,
        read_account=AsyncMock(return_value=ACCOUNT),
        read_orders=AsyncMock(return_value=()),
        read_positions=AsyncMock(return_value=()),
        read_fills=AsyncMock(side_effect=AssertionError("paper has no individual executions")),
    )


@pytest.mark.asyncio
async def test_cumulative_quantity_and_average_price_partial_cancel_and_close(broker):
    r = PaperReconciler()
    report = await r.sample(broker)
    assert report.baseline and not report.changes and not report.round_trips
    assert not (await r.sample(broker)).baseline
    assert not r.completed(CODE, "buy", "sell")

    broker.read_orders.return_value = (BUY,)
    broker.read_positions.return_value = (position(1),)
    first = await r.sample(broker)
    assert first.changes == (PaperChange("buy", CODE, "BUY", 1, Decimal("1.50")),)
    assert (await r.sample(broker)).changes == ()

    # Weighted total 3 x 1.60 less the original 1 x 1.50. Not 2 x the new average.
    cancelled = replace(
        BUY, filled_quantity=3, average_fill_price=Decimal("1.60"), status="CANCELLED"
    )
    broker.read_orders.return_value = (cancelled,)
    broker.read_positions.return_value = (position(3),)
    last = await r.sample(broker)
    assert last.changes == (PaperChange("buy", CODE, "BUY", 2, Decimal("3.30")),)
    assert not last.round_trips
    assert not (await r.sample(broker)).changes

    broker.read_orders.return_value = (
        replace(SELL, quantity=3, status="PARTIALLY_FILLED"),
        cancelled,
    )
    broker.read_positions.return_value = (position(2),)
    assert (await r.sample(broker)).changes[0].quantity == 1
    assert not r.completed(CODE, "buy", "sell")
    broker.read_orders.return_value = (cancelled, replace(SELL, quantity=3, filled_quantity=3))
    broker.read_positions.return_value = ()
    closed = await r.sample(broker)
    assert closed.changes == (PaperChange("sell", CODE, "SELL", 2, Decimal("3")),)
    assert closed.round_trips == {CODE}
    assert r.completed(CODE, "buy", "sell")
    assert not r.completed(CODE, "buy", "other")
    assert not r.completed("US.OTHER", "buy", "sell")
    assert not (await r.sample(broker)).changes
    broker.read_fills.assert_not_awaited()


@pytest.mark.asyncio
async def test_paper_restart_and_unobserved_round_trip_are_not_lifecycle_evidence(broker):
    tracker = PaperReconciler()
    await tracker.sample(broker)
    broker.read_orders.return_value = (replace(BUY, status="CANCELLED"), SELL)
    report = await tracker.sample(broker)
    assert len(report.changes) == 2 and not report.round_trips
    baseline = await PaperReconciler().sample(broker)
    assert baseline.baseline and not baseline.changes and not baseline.round_trips


@pytest.mark.asyncio
async def test_inconsistent_positions_do_not_advance_or_double_count(broker):
    tracker = PaperReconciler()
    await tracker.sample(broker)
    broker.read_orders.return_value = (BUY,)
    with pytest.raises(PersonalBrokerError, match="POSITION_MISMATCH"):
        await tracker.sample(broker)
    broker.read_positions.side_effect = TimeoutError
    with pytest.raises(PersonalBrokerError, match="SNAPSHOT_FAILED"):
        await tracker.sample(broker)
    broker.read_positions.side_effect = None
    broker.read_positions.return_value = (position(1),)
    assert len((await tracker.sample(broker)).changes) == 1
    broker.read_positions.return_value = ()
    with pytest.raises(PersonalBrokerError, match="POSITION_MISMATCH"):
        await tracker.sample(broker)
    broker.read_positions.return_value = (position(1),)
    assert not (await tracker.sample(broker)).changes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("orders", "error"),
    [
        ((), "MISSING_ORDER"),
        ((BUY, BUY), "DUPLICATE_ORDER"),
        ((replace(BUY, updated_at=NOW - timedelta(seconds=1)),), "ORDER_REGRESSED"),
        (
            (replace(BUY, filled_quantity=0, status="SUBMITTED", average_fill_price=None),),
            "ORDER_REGRESSED",
        ),
        ((replace(BUY, average_fill_price=None),), "INVALID_AVERAGE"),
        ((replace(BUY, average_fill_price=Decimal("NaN")),), "INVALID_AVERAGE"),
        ((replace(BUY, average_fill_price=Decimal(2)),), "VALUE_CHANGED"),
        (
            (replace(BUY, filled_quantity=2, average_fill_price=Decimal("0.5")),),
            "INVALID_INCREMENTAL",
        ),
        ((replace(BUY, side="SELL"),), "ORDER_CHANGED"),
        ((replace(BUY, updated_at=None),), "INVALID_ORDER"),
        ((replace(BUY, filled_quantity=5),), "INVALID_ORDER"),
        ((replace(BUY, status="FILLED"),), "INCONSISTENT_ORDER"),
        ((replace(BUY, status="PENDING"),), "INCONSISTENT_ORDER"),
    ],
)
async def test_order_validation_rejects_missing_stale_or_inconsistent_samples(
    broker, orders, error
):
    tracker = PaperReconciler()
    broker.read_orders.return_value = (BUY,)
    broker.read_positions.return_value = (position(1),)
    await tracker.sample(broker)
    broker.read_orders.return_value = orders
    with pytest.raises(PersonalBrokerError, match=error):
        await tracker.sample(broker)
    broker.read_orders.return_value = (BUY,)
    assert not (await tracker.sample(broker)).changes


@pytest.mark.asyncio
async def test_account_change_stale_poll_and_terminal_regression(broker):
    tracker = PaperReconciler()
    broker.read_orders.return_value = (replace(BUY, status="CANCELLED"),)
    broker.read_positions.return_value = (position(1),)
    await tracker.sample(broker)
    broker.read_account.return_value = replace(ACCOUNT, account_ref="different")
    with pytest.raises(PersonalBrokerError, match="ACCOUNT_CHANGED"):
        await tracker.sample(broker)
    broker.read_account.return_value = replace(ACCOUNT, observed_at=NOW - timedelta(seconds=1))
    with pytest.raises(PersonalBrokerError, match="STALE_SNAPSHOT"):
        await tracker.sample(broker)
    broker.read_account.return_value = ACCOUNT
    broker.read_orders.return_value = (BUY,)
    with pytest.raises(PersonalBrokerError, match="TERMINAL_ORDER_CHANGED"):
        await tracker.sample(broker)


@pytest.mark.asyncio
async def test_simulation_requires_explicit_environment_and_dry_run(broker):
    tracker = PaperReconciler()
    broker.environment = PersonalBrokerEnvironment.REAL
    with pytest.raises(PersonalBrokerError, match="REQUIRES_SIMULATE_DRY_RUN"):
        await tracker.sample(broker)
    broker.environment = PersonalBrokerEnvironment.SIMULATE
    broker.execution_mode = PersonalExecutionMode.LIVE
    with pytest.raises(PersonalBrokerError, match="REQUIRES_SIMULATE_DRY_RUN"):
        await tracker.sample(broker)
    broker.read_account.assert_not_awaited()


@pytest.mark.asyncio
async def test_probe_readability_is_not_lifecycle_and_real_requires_executions(
    broker, monkeypatch, capsys
):
    settings = SimpleNamespace(
        assert_personal_execution_safety=Mock(),
        personal_execution_mode=broker.execution_mode,
        personal_auto_trading_enabled=False,
        personal_flow_enabled=True,
        personal_broker_environment=broker.environment,
        personal_broker_account_id=None,
        personal_moomoo_security_firm=None,
        moomoo_host="fake",
        moomoo_port=1,
    )
    monkeypatch.setattr(verify_script.socket, "create_connection", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(verify_script, "MoomooPersonalBroker", lambda **kw: broker)
    assert await verify_script.verify(settings) == 0
    text = capsys.readouterr().out
    assert "result=READ_ONLY_PASS" in text and "simulation_lifecycle=PENDING" in text
    assert "sample=BASELINE_ONLY" in text and "live_switch=NOT_AUTHORIZED" in text
    assert "account_ref=" not in text
    broker.read_fills.assert_not_awaited()
    broker.environment = settings.personal_broker_environment = PersonalBrokerEnvironment.REAL
    broker.read_fills.side_effect = PersonalBrokerError("MOOMOO_FILL_LIST_FAILED")
    assert await verify_script.verify(settings) == 3
    assert "broker_read=BLOCKED reason=MOOMOO_FILL_LIST_FAILED" in capsys.readouterr().out
    broker.read_fills.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["CANCELLED", "PARTIALLY_FILLED"])
async def test_day_rollover_retires_only_prior_terminal_orders(broker, status):
    tracker = PaperReconciler()
    await tracker.sample(broker)
    broker.read_positions.return_value = (position(1),)
    broker.read_orders.return_value = (replace(BUY, status=status),)
    await tracker.sample(broker)
    broker.read_orders.return_value = ()
    with pytest.raises(PersonalBrokerError, match="PAPER_MISSING_ORDER"):
        await tracker.sample(broker)
    broker.read_account.return_value = replace(ACCOUNT, observed_at=NOW + timedelta(days=1))
    if status == "PARTIALLY_FILLED":
        with pytest.raises(PersonalBrokerError, match="PAPER_MISSING_ORDER"):
            await tracker.sample(broker)
        return
    report = await tracker.sample(broker)
    assert not report.changes and not report.round_trips
    broker.read_orders.return_value = (replace(SELL, updated_at=NOW + timedelta(days=1)),)
    broker.read_positions.return_value = ()
    assert not (await tracker.sample(broker)).round_trips
