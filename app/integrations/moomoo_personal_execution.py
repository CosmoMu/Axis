from __future__ import annotations

import asyncio
import hashlib
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from app.domain.personal_execution import (
    PersonalBrokerEnvironment,
    PersonalExecutionMode,
    PersonalQuote,
)

ET = ZoneInfo("America/New_York")


class PersonalBrokerError(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class BrokerAccount:
    account_ref: str
    equity: Decimal | None
    buying_power: Decimal | None
    cash: Decimal | None
    observed_at: datetime


@dataclass(frozen=True, slots=True)
class BrokerPosition:
    contract_code: str
    quantity: int | Decimal
    sellable_quantity: int
    average_cost: Decimal | None
    current_price: Decimal | None
    realized_pnl: Decimal | None
    inventory_only: bool = False


@dataclass(frozen=True, slots=True)
class BrokerOrder:
    broker_order_id: str
    contract_code: str
    side: str
    quantity: int
    filled_quantity: int
    limit_price: Decimal | None
    average_fill_price: Decimal | None
    status: str
    remark: str | None
    updated_at: datetime | None
    funds_rejected: bool = False


@dataclass(frozen=True, slots=True)
class PaperSnapshot:
    """Order totals and inventory from one simulation account. No individual fills."""

    account: BrokerAccount
    positions: tuple[BrokerPosition, ...]
    orders: tuple[BrokerOrder, ...]


@dataclass(frozen=True, slots=True)
class BrokerFill:
    broker_fill_id: str
    broker_order_id: str | None
    contract_code: str
    side: str
    quantity: int
    fill_price: Decimal
    executed_at: datetime


@dataclass(frozen=True, slots=True)
class BrokerOrderAck:
    broker_order_id: str
    status: str
    submitted_at: datetime


class PersonalBroker(Protocol):
    async def read_account(self) -> BrokerAccount: ...

    async def read_positions(self) -> tuple[BrokerPosition, ...]: ...

    async def read_orders(self) -> tuple[BrokerOrder, ...]: ...

    async def read_fills(self) -> tuple[BrokerFill, ...]: ...

    async def read_quote(self, contract_code: str) -> PersonalQuote: ...

    async def max_cash_buy(self, contract_code: str, limit_price: Decimal) -> int: ...

    async def place_limit_order(
        self,
        *,
        contract_code: str,
        side: str,
        quantity: int,
        limit_price: Decimal,
        purpose: str,
        idempotency_key: str,
    ) -> BrokerOrderAck: ...

    async def cancel_order(self, broker_order_id: str) -> None: ...


def mask_account_id(value: object) -> str:
    normalized = str(value).strip()
    if not normalized:
        raise PersonalBrokerError("MOOMOO_ACCOUNT_UNAVAILABLE")
    return "acct_" + hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def _enum_name(value: object) -> str:
    rendered = str(value or "").strip()
    return rendered.rsplit(".", 1)[-1].upper()


def _decimal(value: object, *, allow_zero: bool = True) -> Decimal | None:
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not parsed.is_finite() or parsed < 0 or (not allow_zero and parsed == 0):
        return None
    return parsed


def _signed_decimal(value: object) -> Decimal | None:
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def _integer(value: object) -> int:
    parsed = _decimal(value)
    return max(0, int(parsed or 0))


def _timestamp(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=ET)
    if not isinstance(value, str) or not value.strip():
        return None
    for pattern in (
        "%Y-%m-%d %H:%M:%S.%f",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M:%S.%f %Z",
    ):
        with suppress(ValueError):
            return datetime.strptime(value.strip(), pattern).replace(tzinfo=ET)
    return None


def _rows(frame: object) -> tuple[dict[str, Any], ...]:
    if not hasattr(frame, "iterrows"):
        return ()
    return tuple(row.to_dict() for _, row in frame.iterrows())


def _trade_rows(frame: object, required: set[str], *, paper: bool) -> tuple[dict[str, Any], ...]:
    # An empty, schema-valid response is a flat snapshot; a missing response is not.
    if not hasattr(frame, "iterrows") or not required.issubset(getattr(frame, "columns", ())):
        raise PersonalBrokerError(
            "PAPER_INCOMPLETE_RESPONSE" if paper else "MOOMOO_INCOMPLETE_RESPONSE"
        )
    return _rows(frame)


def _whole_qty(value: object, *, paper: bool) -> int:
    number = _decimal(value)
    if number is None or number != number.to_integral_value():
        raise PersonalBrokerError("PAPER_INVALID_QUANTITY" if paper else "MOOMOO_INVALID_QUANTITY")
    return int(number)


def _status(value: object) -> str:
    name = _enum_name(value)
    # Pending cancellations still reserve their unfilled quantity. A reversed
    # execution (FILL_CANCELLED) is not evidence of an order cancellation.
    if name in {"SUBMITTED", "SUBMITTING", "WAITING_SUBMIT", "CANCELLING_ALL"}:
        return "SUBMITTED"
    if name in {"FILLED_PART", "PARTIALLY_FILLED", "CANCELLING_PART"}:
        return "PARTIALLY_FILLED"
    if name in {"FILLED_ALL", "FILLED"}:
        return "FILLED"
    if name in {"CANCELLED", "CANCELLED_ALL", "CANCELLED_PART", "DELETED", "DISABLED"}:
        return "CANCELLED"
    if name in {"SUBMIT_FAILED", "FAILED", "REJECTED"}:
        return "REJECTED"
    return "PENDING"


def _valid_id(value: str) -> bool:
    return bool(value and value.strip().upper() not in {"", "N/A", "NAN", "NONE", "<NA>"})


def _funds_rejected(message: object) -> bool:
    # Only a classification crosses the adapter boundary, never the raw broker error.
    text = str(message).casefold()
    return any(
        phrase in text
        for phrase in (
            "insufficient funds",
            "insufficient cash",
            "insufficient buying power",
            "insufficient balance",
            "not enough buying power",
            "not enough cash",
            "资金不足",
            "现金不足",
            "余额不足",
            "购买力不足",
            "可用资金不足",
            "資金不足",
            "現金不足",
            "餘額不足",
            "購買力不足",
        )
    )


def validate_broker_order(order: BrokerOrder, *, paper: bool) -> None:
    source = "PAPER" if paper else "MOOMOO"
    qty, done = order.quantity, order.filled_quantity
    if (
        not _valid_id(order.broker_order_id)
        or not _valid_id(order.contract_code)
        or order.side not in {"BUY", "SELL"}
        or type(qty) is not int
        or type(done) is not int
        or qty <= 0
        or not 0 <= done <= qty
        or order.updated_at is None
        or order.updated_at.tzinfo is None
    ):
        raise PersonalBrokerError(f"{source}_INVALID_ORDER")
    if not {
        "SUBMITTED": done == 0,
        "PARTIALLY_FILLED": 0 < done < qty,
        "FILLED": done == qty,
        "CANCELLED": done < qty,
        "REJECTED": done == 0,
    }.get(order.status, False):
        raise PersonalBrokerError(f"{source}_INCONSISTENT_ORDER_STATUS")
    avg = order.average_fill_price
    if done and (avg is None or not avg.is_finite() or avg <= 0):
        raise PersonalBrokerError(f"{source}_INVALID_AVERAGE_FILL_PRICE")
    if not done and avg is not None and avg != 0:
        raise PersonalBrokerError(f"{source}_AVERAGE_WITHOUT_QUANTITY")


class MoomooPersonalBroker:
    """Owner-only Moomoo adapter; account identifiers never leave this boundary unmasked."""

    def __init__(
        self,
        *,
        host: str,
        port: int,
        environment: PersonalBrokerEnvironment,
        execution_mode: PersonalExecutionMode,
        account_id: str | None = None,
        security_firm: str | None = None,
        live_write_validated: bool = False,
        flow_only: bool = False,
    ) -> None:
        self.host = host
        self.port = port
        self.environment = environment
        self.execution_mode = execution_mode
        self.account_id = account_id.strip() if account_id else None
        self.security_firm = security_firm.strip().upper() if security_firm else None
        self.live_write_validated = live_write_validated
        self.flow_only = flow_only
        self._resolved_account_id: int | None = None

    async def read_account(self) -> BrokerAccount:
        return await asyncio.to_thread(self._read_account_sync)

    async def read_positions(self) -> tuple[BrokerPosition, ...]:
        return await asyncio.to_thread(self._read_positions_sync)

    async def read_orders(self) -> tuple[BrokerOrder, ...]:
        return await asyncio.to_thread(self._read_orders_sync)

    async def read_fills(self) -> tuple[BrokerFill, ...]:
        if self.environment is not PersonalBrokerEnvironment.REAL:
            raise PersonalBrokerError("PAPER_INDIVIDUAL_FILLS_UNAVAILABLE")
        return await asyncio.to_thread(self._read_fills_sync)

    async def read_quote(self, contract_code: str) -> PersonalQuote:
        return await asyncio.to_thread(self._read_quote_sync, contract_code)

    async def max_cash_buy(self, contract_code: str, limit_price: Decimal) -> int:
        """Query the pinned account at the exact limit. Never use margin capacity."""

        def query(context: Any, account_id: int, sdk: dict[str, Any]) -> int:
            ret, result = context.acctradinginfo_query(
                order_type=sdk["OrderType"].NORMAL,
                code=contract_code,
                price=float(limit_price),
                trd_env=self._trd_env(sdk),
                acc_id=account_id,
            )
            if ret != sdk["RET_OK"]:
                if _funds_rejected(result):
                    return 0
                raise PersonalBrokerError("FLOW_CASH_CHECK_UNAVAILABLE")
            rows = _rows(result)
            value = _decimal(rows[0].get("max_cash_buy")) if len(rows) == 1 else None
            if value is None or value != value.to_integral_value():
                raise PersonalBrokerError("FLOW_CASH_CHECK_UNAVAILABLE")
            return int(value)

        return await asyncio.to_thread(self._with_trade, query)

    def _require_live_write(self) -> None:
        if self.execution_mode is not PersonalExecutionMode.LIVE:
            raise PersonalBrokerError("BROKER_WRITE_BLOCKED_DRY_RUN")
        if self.environment is not PersonalBrokerEnvironment.REAL:
            raise PersonalBrokerError("BROKER_WRITE_BLOCKED_ENVIRONMENT")
        if not self.live_write_validated:
            raise PersonalBrokerError("BROKER_WRITE_BLOCKED_LIVE_NOT_VALIDATED")

    async def place_limit_order(
        self,
        *,
        contract_code: str,
        side: str,
        quantity: int,
        limit_price: Decimal,
        purpose: str,
        idempotency_key: str,
    ) -> BrokerOrderAck:
        self._require_live_write()
        return await asyncio.to_thread(
            self._place_limit_order_sync,
            contract_code,
            side,
            quantity,
            limit_price,
            purpose,
            idempotency_key,
        )

    async def cancel_order(self, broker_order_id: str) -> None:
        self._require_live_write()
        await asyncio.to_thread(self._cancel_order_sync, broker_order_id)

    def _sdk(self) -> dict[str, Any]:
        try:
            from moomoo import (
                RET_OK,
                Currency,
                ModifyOrderOp,
                OpenQuoteContext,
                OpenSecTradeContext,
                OrderType,
                SecurityFirm,
                SysConfig,
                TrdEnv,
                TrdMarket,
                TrdSide,
            )
        except Exception as exc:
            raise PersonalBrokerError("MOOMOO_SDK_UNAVAILABLE") from exc
        SysConfig.enable_console_log(False)
        return {
            "RET_OK": RET_OK,
            "Currency": Currency,
            "ModifyOrderOp": ModifyOrderOp,
            "OpenQuoteContext": OpenQuoteContext,
            "OpenSecTradeContext": OpenSecTradeContext,
            "OrderType": OrderType,
            "SecurityFirm": SecurityFirm,
            "TrdEnv": TrdEnv,
            "TrdMarket": TrdMarket,
            "TrdSide": TrdSide,
        }

    def _trade_context(self, sdk: dict[str, Any]) -> Any:
        firm = getattr(sdk["SecurityFirm"], self.security_firm or "NONE", None)
        if firm is None:
            raise PersonalBrokerError("MOOMOO_SECURITY_FIRM_INVALID")
        return sdk["OpenSecTradeContext"](
            filter_trdmarket=sdk["TrdMarket"].NONE,
            host=self.host,
            port=self.port,
            security_firm=firm,
        )

    def _trd_env(self, sdk: dict[str, Any]) -> Any:
        return getattr(sdk["TrdEnv"], self.environment.value)

    def _select_account(self, context: Any, sdk: dict[str, Any]) -> int:
        # Re-read permissions even after the first successful connection. A cached
        # ID pins the observer to one account, never authorizes a stale selection.
        real = self.environment is PersonalBrokerEnvironment.REAL
        if real and (
            not self.account_id or not self.security_firm or self.security_firm in {"NONE", "N/A"}
        ):
            raise PersonalBrokerError("MOOMOO_REAL_ACCOUNT_AND_FIRM_REQUIRED")
        ret, frame = context.get_acc_list()
        if ret != sdk["RET_OK"]:
            raise PersonalBrokerError("MOOMOO_ACCOUNT_LIST_FAILED")
        expected_environment = self.environment.value
        candidates = []
        for row in _rows(frame):
            account_id = row.get("acc_id")
            if account_id is None or _enum_name(row.get("trd_env")) != expected_environment:
                continue
            if _enum_name(row.get("acc_status")) != "ACTIVE":
                continue
            if _enum_name(row.get("acc_role")) == "MASTER":
                continue
            firm = _enum_name(row.get("security_firm"))
            # US simulator accounts can report N/A even with a Canadian securities context.
            if not firm or (firm != self.security_firm and (real or firm != "N/A")):
                continue
            if not str(account_id).isdecimal() or int(account_id) <= 0:
                continue
            raw_markets = row.get("trdmarket_auth") or []
            markets = (
                {_enum_name(item) for item in raw_markets}
                if isinstance(raw_markets, (list, tuple))
                else {_enum_name(item) for item in str(raw_markets).strip("[]").split(",")}
            )
            if "US" not in markets:
                continue
            if self.account_id and str(account_id) != self.account_id:
                continue
            candidates.append(int(account_id))
        if len(candidates) != 1:
            code = "MOOMOO_ACCOUNT_REQUIRED" if candidates else "MOOMOO_ACCOUNT_UNAVAILABLE"
            raise PersonalBrokerError(code)
        if self._resolved_account_id is not None and self._resolved_account_id != candidates[0]:
            raise PersonalBrokerError("MOOMOO_ACCOUNT_CHANGED")
        self._resolved_account_id = candidates[0]
        return candidates[0]

    def _with_trade(self, callback: Any) -> Any:
        sdk = self._sdk()
        context = None
        try:
            context = self._trade_context(sdk)
            account_id = self._select_account(context, sdk)
            return callback(context, account_id, sdk)
        except PersonalBrokerError:
            raise
        except Exception as exc:
            raise PersonalBrokerError("MOOMOO_TRADE_CONNECTION_FAILED") from exc
        finally:
            if context is not None:
                with suppress(Exception):
                    context.close()

    def paper_snapshot(self, context: Any = None) -> PaperSnapshot:
        """Read one SIMULATE snapshot. An optional caller-owned SDK context stays open."""
        if (
            self.environment is not PersonalBrokerEnvironment.SIMULATE
            or self.execution_mode is not PersonalExecutionMode.DRY_RUN
        ):
            raise PersonalBrokerError("PAPER_REQUIRES_SIMULATE_DRY_RUN")

        def capture(ctx: Any, account_id: int, sdk: dict[str, Any]) -> PaperSnapshot:
            account = self._query_account(ctx, account_id, sdk)
            orders = self._query_orders(ctx, account_id, sdk)
            positions = self._query_positions(ctx, account_id, sdk)
            return PaperSnapshot(account, positions, orders)

        if context is None:
            return self._with_trade(capture)
        sdk = self._sdk()
        try:
            return capture(context, self._select_account(context, sdk), sdk)
        except PersonalBrokerError:
            raise
        except Exception as exc:
            raise PersonalBrokerError("MOOMOO_TRADE_CONNECTION_FAILED") from exc

    def _read_account_sync(self) -> BrokerAccount:
        return self._with_trade(self._query_account)

    def _query_account(self, context: Any, account_id: int, sdk: dict[str, Any]) -> BrokerAccount:
        ret, frame = context.accinfo_query(
            currency=sdk["Currency"].USD,
            trd_env=self._trd_env(sdk),
            acc_id=account_id,
            refresh_cache=True,
        )
        rows = _rows(frame)
        if ret != sdk["RET_OK"] or len(rows) != 1:
            raise PersonalBrokerError("MOOMOO_ACCOUNT_READ_FAILED")
        row = rows[0]
        currency = _enum_name(row.get("currency"))
        if self.environment is PersonalBrokerEnvironment.SIMULATE and currency == "N/A":
            # Some simulators omit the requested account currency. Keep unknown
            # amounts unavailable. Inventory checks need no currency conversion.
            return BrokerAccount(
                account_ref=mask_account_id(account_id),
                equity=_decimal(row.get("usd_assets")),
                buying_power=_decimal(row.get("usd_net_cash_power")),
                cash=_decimal(row.get("us_cash")),
                observed_at=datetime.now(UTC),
            )
        if currency != "USD":
            raise PersonalBrokerError("MOOMOO_ACCOUNT_CURRENCY_NOT_USD")
        equity = _decimal(row.get("total_assets"))
        if self.environment is PersonalBrokerEnvironment.REAL:
            # Total cash can aggregate other currencies. Negative USD is not spendable.
            usd = _signed_decimal(row.get("us_cash"))
            power = _signed_decimal(row.get("usd_net_cash_power"))
            return BrokerAccount(
                account_ref=mask_account_id(account_id),
                equity=equity,
                buying_power=max(Decimal(0), power) if power is not None else None,
                cash=max(Decimal(0), usd) if usd is not None else None,
                observed_at=datetime.now(UTC),
            )
        buying_power = _decimal(row.get("power"))
        if buying_power is None:
            buying_power = _decimal(row.get("buying_power"))
        cash = _decimal(row.get("cash"))
        if buying_power is None:
            initial_margin = _decimal(row.get("initial_margin"))
            if equity is not None and initial_margin is not None:
                buying_power = max(Decimal("0"), equity - initial_margin)
        return BrokerAccount(
            account_ref=mask_account_id(account_id),
            equity=equity,
            buying_power=buying_power,
            cash=cash,
            observed_at=datetime.now(UTC),
        )

    def _read_positions_sync(self) -> tuple[BrokerPosition, ...]:
        return self._with_trade(self._query_positions)

    def _query_positions(
        self, context: Any, account_id: int, sdk: dict[str, Any]
    ) -> tuple[BrokerPosition, ...]:
        ret, frame = context.position_list_query(
            trd_env=self._trd_env(sdk),
            acc_id=account_id,
            refresh_cache=True,
            show_option_strategy_view=False,
        )
        if ret != sdk["RET_OK"]:
            raise PersonalBrokerError("MOOMOO_POSITION_LIST_FAILED")
        paper = self.environment is PersonalBrokerEnvironment.SIMULATE
        source = "PAPER" if paper else "MOOMOO"
        rows = _trade_rows(frame, {"code", "qty", "can_sell_qty"}, paper=paper)
        output = []
        seen = set()
        for row in rows:
            code = str(row.get("code") or "").strip().upper()
            amount = _signed_decimal(row.get("qty"))
            short = _enum_name(row.get("position_side")) == "SHORT"
            if (
                self.flow_only
                and not paper
                and amount
                and (
                    short
                    or amount != amount.to_integral_value()
                    or _enum_name(row.get("position_type")) == "LEG"
                )
            ):
                # Retain the occupied symbol. Never grant a sellable quantity for a
                # short, a strategy leg or fractional shares belonging to the owner.
                if not _valid_id(code) or code in seen or (amount < 0 and not short):
                    raise PersonalBrokerError("MOOMOO_INVALID_POSITION")
                seen.add(code)
                output.append(
                    BrokerPosition(
                        contract_code=code,
                        quantity=-abs(amount) if short else amount,
                        sellable_quantity=0,
                        average_cost=_decimal(row.get("average_cost"), allow_zero=False),
                        current_price=_decimal(row.get("nominal_price"), allow_zero=False),
                        realized_pnl=_signed_decimal(row.get("realized_pl")),
                        inventory_only=True,
                    )
                )
                continue
            quantity = _whole_qty(row.get("qty"), paper=paper)
            sellable = _whole_qty(row.get("can_sell_qty"), paper=paper)
            if not _valid_id(code) or sellable > quantity or code in seen:
                raise PersonalBrokerError(f"{source}_INVALID_POSITION")
            seen.add(code)
            if quantity == 0:
                continue
            if _enum_name(row.get("position_side")) == "SHORT":
                raise PersonalBrokerError(f"{source}_SHORT_POSITION")
            average_cost = _decimal(row.get("average_cost"), allow_zero=False)
            if average_cost is None and row.get("cost_price_valid") is True:
                average_cost = _decimal(row.get("cost_price"), allow_zero=False)
            if average_cost is None:
                # Dropping a live position would look like a broker-confirmed exit.
                raise PersonalBrokerError(f"{source}_INVALID_POSITION")
            output.append(
                BrokerPosition(
                    contract_code=code,
                    quantity=quantity,
                    sellable_quantity=sellable,
                    average_cost=average_cost,
                    current_price=_decimal(row.get("nominal_price"), allow_zero=False),
                    realized_pnl=_signed_decimal(row.get("realized_pl")),
                )
            )
        return tuple(output)

    def _read_orders_sync(self) -> tuple[BrokerOrder, ...]:
        return self._with_trade(self._query_orders)

    def _query_orders(
        self, context: Any, account_id: int, sdk: dict[str, Any]
    ) -> tuple[BrokerOrder, ...]:
        ret, frame = context.order_list_query(
            trd_env=self._trd_env(sdk),
            acc_id=account_id,
            refresh_cache=True,
        )
        if ret != sdk["RET_OK"]:
            raise PersonalBrokerError("MOOMOO_ORDER_LIST_FAILED")
        paper = self.environment is PersonalBrokerEnvironment.SIMULATE
        source = "PAPER" if paper else "MOOMOO"
        rows = _trade_rows(
            frame,
            {
                "order_id",
                "code",
                "trd_side",
                "qty",
                "dealt_qty",
                "dealt_avg_price",
                "order_status",
                "updated_time",
            },
            paper=paper,
        )
        output = []
        seen = set()
        for row in rows:
            oid = str(row.get("order_id") or "").strip()
            if not _valid_id(oid):
                raise PersonalBrokerError(f"{source}_MISSING_ORDER_ID")
            if oid in seen:
                raise PersonalBrokerError(f"{source}_DUPLICATE_ORDER_ID")
            seen.add(oid)
            raw_status = _enum_name(row.get("order_status"))
            if raw_status == "FILL_CANCELLED":
                raise PersonalBrokerError(f"{source}_FILL_REVERSED")
            done = _whole_qty(row.get("dealt_qty"), paper=paper)
            if (raw_status == "CANCELLED_ALL" and done) or (
                raw_status == "CANCELLED_PART" and not done
            ):
                raise PersonalBrokerError(f"{source}_INCONSISTENT_ORDER_STATUS")
            order = BrokerOrder(
                broker_order_id=oid,
                contract_code=str(row.get("code") or "").strip().upper(),
                side=_enum_name(row.get("trd_side")),
                quantity=_whole_qty(row.get("qty"), paper=paper),
                filled_quantity=done,
                limit_price=_decimal(row.get("price"), allow_zero=False),
                average_fill_price=_decimal(row.get("dealt_avg_price"), allow_zero=False),
                status=_status(row.get("order_status")),
                remark=str(row.get("remark") or "") or None,
                updated_at=_timestamp(row.get("updated_time")),
                funds_rejected=(
                    _status(raw_status) == "REJECTED" and _funds_rejected(row.get("last_err_msg"))
                ),
            )
            validate_broker_order(order, paper=paper)
            output.append(order)
        return tuple(output)

    def _read_fills_sync(self) -> tuple[BrokerFill, ...]:
        if self.environment is not PersonalBrokerEnvironment.REAL:
            raise PersonalBrokerError("PAPER_INDIVIDUAL_FILLS_UNAVAILABLE")

        def query(context: Any, account_id: int, sdk: dict[str, Any]) -> tuple[BrokerFill, ...]:
            ret, frame = context.deal_list_query(
                trd_env=self._trd_env(sdk),
                acc_id=account_id,
                refresh_cache=True,
            )
            if ret != sdk["RET_OK"]:
                raise PersonalBrokerError("MOOMOO_FILL_LIST_FAILED")
            rows = _trade_rows(
                frame, {"deal_id", "code", "qty", "price", "create_time", "trd_side"}, paper=False
            )
            output = []
            seen = set()
            for row in rows:
                fill_id = str(row.get("deal_id") or "").strip()
                quantity = _whole_qty(row.get("qty"), paper=False)
                price = _decimal(row.get("price"), allow_zero=False)
                executed = _timestamp(row.get("create_time"))
                code = str(row.get("code") or "").strip().upper()
                side = _enum_name(row.get("trd_side"))
                if (
                    not _valid_id(fill_id)
                    or fill_id in seen
                    or not _valid_id(code)
                    or quantity <= 0
                    or price is None
                    or executed is None
                    or side not in {"BUY", "SELL"}
                    or _enum_name(row.get("status")) not in {"", "N/A", "OK"}
                ):
                    raise PersonalBrokerError("MOOMOO_INVALID_FILL")
                seen.add(fill_id)
                output.append(
                    BrokerFill(
                        broker_fill_id=fill_id,
                        broker_order_id=str(row.get("order_id") or "") or None,
                        contract_code=code,
                        side=side,
                        quantity=quantity,
                        fill_price=price,
                        executed_at=executed,
                    )
                )
            return tuple(output)

        return self._with_trade(query)

    def _read_quote_sync(self, contract_code: str) -> PersonalQuote:
        sdk = self._sdk()
        context = None
        try:
            context = sdk["OpenQuoteContext"](host=self.host, port=self.port)
            ret, frame = context.get_market_snapshot([contract_code])
            rows = _rows(frame)
            if ret != sdk["RET_OK"] or not rows:
                raise PersonalBrokerError("MOOMOO_QUOTE_UNAVAILABLE")
            row = rows[0]
            bid = _decimal(row.get("bid_price"), allow_zero=False)
            ask = _decimal(row.get("ask_price"), allow_zero=False)
            observed_at = _timestamp(row.get("update_time"))
            if bid is None or ask is None or observed_at is None or ask < bid:
                raise PersonalBrokerError("MOOMOO_QUOTE_INVALID")
            return PersonalQuote(
                contract_code=contract_code,
                bid=bid,
                ask=ask,
                last=_decimal(row.get("last_price"), allow_zero=False),
                observed_at=observed_at,
                volume=_integer(row.get("volume")) or None,
                open_interest=_integer(row.get("option_open_interest")) or None,
                ask_size=_integer(row.get("ask_vol")) if "ask_vol" in row else None,
            )
        except PersonalBrokerError:
            raise
        except Exception as exc:
            raise PersonalBrokerError("MOOMOO_QUOTE_CONNECTION_FAILED") from exc
        finally:
            if context is not None:
                with suppress(Exception):
                    context.close()

    def _place_limit_order_sync(
        self,
        contract_code: str,
        side: str,
        quantity: int,
        limit_price: Decimal,
        purpose: str,
        idempotency_key: str,
    ) -> BrokerOrderAck:
        self._require_live_write()

        def submit(context: Any, account_id: int, sdk: dict[str, Any]) -> BrokerOrderAck:
            self._require_live_write()
            trading_side = getattr(sdk["TrdSide"], side)
            ret, frame = context.place_order(
                price=float(limit_price),
                qty=quantity,
                code=contract_code,
                trd_side=trading_side,
                order_type=sdk["OrderType"].NORMAL,
                trd_env=self._trd_env(sdk),
                acc_id=account_id,
                remark=f"AXIS-{purpose}-{idempotency_key[:12]}",
            )
            rows = _rows(frame)
            if ret != sdk["RET_OK"] or not rows:
                if ret != sdk["RET_OK"] and any(
                    phrase in str(frame).casefold()
                    for phrase in (
                        "unlock trade",
                        "please unlock",
                        "trading is locked",
                        "unlock needed",
                        "解锁交易",
                        "交易未解锁",
                        "交易解锁",
                        "交易已锁定",
                        "解鎖交易",
                        "交易未解鎖",
                        "交易解鎖",
                        "交易已鎖定",
                    )
                ):
                    raise PersonalBrokerError("FLOW_BROKER_LOCKED")
                if ret != sdk["RET_OK"] and side == "BUY" and _funds_rejected(frame):
                    raise PersonalBrokerError("FLOW_BROKER_FUNDS_REJECTED")
                raise PersonalBrokerError("BROKER_ORDER_REJECTED")
            row = rows[0]
            broker_order_id = str(row.get("order_id") or "").strip()
            if not broker_order_id:
                raise PersonalBrokerError("BROKER_ACK_INVALID")
            return BrokerOrderAck(
                broker_order_id=broker_order_id,
                status=_status(row.get("order_status")),
                submitted_at=datetime.now(UTC),
            )

        return self._with_trade(submit)

    def _cancel_order_sync(self, broker_order_id: str) -> None:
        self._require_live_write()

        def cancel(context: Any, account_id: int, sdk: dict[str, Any]) -> None:
            self._require_live_write()
            ret, _ = context.modify_order(
                modify_order_op=sdk["ModifyOrderOp"].CANCEL,
                order_id=broker_order_id,
                qty=0,
                price=0,
                trd_env=self._trd_env(sdk),
                acc_id=account_id,
            )
            if ret != sdk["RET_OK"]:
                raise PersonalBrokerError("BROKER_ORDER_CANCEL_FAILED")

        self._with_trade(cancel)
