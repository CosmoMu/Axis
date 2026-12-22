"""One explicit, isolated, one-contract OpenD paper rehearsal. Never imported by AXIS BOT."""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import Settings  # noqa: E402
from app.domain.personal_execution import (  # noqa: E402
    PersonalBrokerEnvironment,
    PersonalExecutionMode,
)
from app.integrations.moomoo_personal_execution import (  # noqa: E402
    MoomooPersonalBroker,
    PersonalBrokerError,
    _rows,
)
from app.services.paper_reconciliation import PaperReconciler  # noqa: E402
from app.services.trading_calendar import ET, TradingCalendarService  # noqa: E402


def require(test: object, error: str) -> None:
    if not test:
        raise PersonalBrokerError(error)


def check_scope(settings: Settings, code: str) -> int:
    settings.assert_personal_execution_safety()
    paper = settings.personal_simulate_account_id
    real = settings.personal_moomoo_account_id
    require(
        settings.personal_broker_environment is PersonalBrokerEnvironment.SIMULATE
        and settings.personal_execution_mode is PersonalExecutionMode.DRY_RUN
        and not settings.personal_auto_trading_enabled
        and settings.moomoo_host in {"127.0.0.1", "localhost"}
        and paper
        and paper.isdecimal()
        and int(paper) > 0
        and real
        and real.isdecimal()
        and int(real) != int(paper)
        and settings.personal_moomoo_security_firm,
        "PAPER_PIN_REQUIRED",
    )
    require(re.fullmatch(r"US\.(?:SPY|QQQ)\d{6}[CP]\d{5,7}", code), "PAPER_CONTRACT_INVALID")
    return int(paper)


async def run(settings: Settings, code: str) -> None:
    paper_id = check_scope(settings, code)
    now = datetime.now(ET)
    calendar = TradingCalendarService()
    require(
        calendar.is_market_open(now)
        and now + timedelta(minutes=10) < calendar.session_close(now.date()),
        "PAPER_MARKET_CLOSED_OR_CLOSING",
    )
    broker = MoomooPersonalBroker(
        host=settings.moomoo_host,
        port=settings.moomoo_port,
        environment=PersonalBrokerEnvironment.SIMULATE,
        execution_mode=PersonalExecutionMode.DRY_RUN,
        account_id=str(paper_id),
        security_firm=settings.personal_moomoo_security_firm,
        live_write_validated=False,
    )
    sdk = broker._sdk()
    ctx = broker._trade_context(sdk)
    tracker = PaperReconciler()
    tag = "AXIS-PAPER-" + uuid4().hex[:10]

    def scope() -> dict:
        require(broker._select_account(ctx, sdk) == paper_id, "PAPER_PIN_CHANGED")
        return dict(acc_id=paper_id, trd_env=sdk["TrdEnv"].SIMULATE)

    async def sample():
        for attempt in range(3):
            try:
                return await tracker.sample(broker, context=ctx)
            except PersonalBrokerError as exc:
                if exc.code != "PAPER_POSITION_MISMATCH" or attempt == 2:
                    raise
                await asyncio.sleep(3)

    async def leg(side: str, initial):
        owned = [p for p in initial.positions if p.contract_code == code]
        require(
            (side == "BUY" and not owned)
            or (
                side == "SELL"
                and len(owned) == 1
                and owned[0].quantity == owned[0].sellable_quantity == 1
            ),
            "PAPER_UNEXPECTED_POSITION",
        )
        q = await broker.read_quote(code)
        require(0 <= (datetime.now(UTC) - q.observed_at).total_seconds() <= 15, "PAPER_STALE_QUOTE")
        if side == "BUY":
            require(
                Decimal("0.30") < q.bid <= q.ask <= Decimal("2.95")
                and q.ask - q.bid <= Decimal("0.05"),
                "PAPER_PRICE_OUTSIDE_BOUNDS",
            )
        price = (
            q.ask + Decimal("0.03")
            if side == "BUY"
            else max(Decimal("0.01"), q.bid - Decimal("0.03"))
        )
        rc, ack = ctx.place_order(
            **scope(),
            code=code,
            qty=1,
            price=float(price),
            order_type=sdk["OrderType"].NORMAL,
            trd_side=getattr(sdk["TrdSide"], side),
            remark=f"{tag}-{side}",
        )
        require(rc == sdk["RET_OK"] and len(_rows(ack)) == 1, "PAPER_" + side + "_REJECTED")
        row = _rows(ack)[0]
        oid = str(row.get("order_id") or "")
        require(
            oid and row.get("code") == code and str(row.get("trd_side")) == side,
            "PAPER_ACK_INVALID",
        )
        print(f"paper_{side}=ACK", flush=True)
        for step in range(6):
            await asyncio.sleep(3.6)
            report = await sample()
            order = next((o for o in report.orders if o.broker_order_id == oid), None)
            if not order:
                continue
            require(
                order.contract_code == code and order.side == side and order.quantity == 1,
                "PAPER_ORDER_MISMATCH",
            )
            if order.status == "FILLED":
                held = [p for p in report.positions if p.contract_code == code]
                if side == "BUY" and held and held[0].sellable_quantity == 0:
                    continue
                require(
                    (side == "BUY" and len(held) == 1 and held[0].quantity == 1)
                    or (side == "SELL" and not held),
                    "PAPER_POSITION_UNEXPECTED",
                )
                print(
                    f"paper_{side}=FILLED qty=1 average={order.average_fill_price} "
                    f"position={len(held)}",
                    flush=True,
                )
                return oid, report
            require(order.status == "SUBMITTED", "PAPER_" + side + "_TERMINAL_UNFILLED")
            if step == 3:
                rc, _ = ctx.modify_order(
                    **scope(),
                    order_id=oid,
                    modify_order_op=sdk["ModifyOrderOp"].CANCEL,
                    qty=0,
                    price=0,
                )
                require(rc == sdk["RET_OK"], "PAPER_CANCEL_NEEDS_RECHECK")
        raise PersonalBrokerError("PAPER_TIMEOUT_RECHECK_BEFORE_RETRY")

    try:
        base = await sample()
        require(
            base.baseline
            and not any(p.contract_code == code for p in base.positions)
            and not any(o.contract_code == code for o in base.orders),
            "PAPER_NOT_CLEAN",
        )
        print("paper_baseline=FLAT", flush=True)
        buy, bought = await leg("BUY", base)
        sell, flat = await leg("SELL", bought)
        require(tracker.completed(code, buy, sell), "PAPER_MISSING_EVIDENCE")
        require(not any(p.contract_code == code for p in flat.positions), "PAPER_NOT_FLAT")
        print("paper_lifecycle=PASS source=ORDER_TOTALS_AND_POSITIONS live_switch=NOT_AUTHORIZED")
    finally:
        ctx.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--simulate-one-round-trip", required=True, metavar="OPTION_CODE")
    args = parser.parse_args()
    try:
        asyncio.run(run(Settings.load(ROOT), args.simulate_one_round_trip))
    except Exception as exc:
        print(
            "result=BLOCKED check_paper_positions_before_retry reason="
            + (exc.code if isinstance(exc, PersonalBrokerError) else type(exc).__name__)
        )
        raise SystemExit(2) from None
