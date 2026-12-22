"""Owner execution boundary for the foreground 5/3/1 book, before Discord delivery.

A quote or submission ACK is never a fill. Public cards and private account receipts
have separate ledgers. A missing or ambiguous receipt must not cause a second order.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import ROUND_DOWN, Decimal

from sqlalchemy import case, func, select

from app.db.models import (
    GuildConfig,
    PersonalExecutionEvent,
    PersonalExecutionSetting,
    PersonalOrder,
    PersonalPosition,
    utc_now,
)
from app.domain.personal_execution import (
    FlowSizeMode,
    PersonalBrokerEnvironment,
    PersonalExecutionMode,
    PersonalFollowScope,
)
from app.integrations.flow_quotes import MAX_SNAPSHOT_AGE
from app.integrations.moomoo_personal_execution import PersonalBrokerError
from app.services.flow import EQUITY_RULE, ETF_RULE, EXIT_LABELS, LIVE_ETFS
from app.services.flow_loss_guard import daily_loss_guard
from app.services.flow_plan import PRIMARY
from app.services.flow_universe import live_symbols
from app.services.personal_execution import (
    ACTIVE_ORDER_STATUSES,
    ACTIVE_POSITION_STATUSES,
    PersonalExecutionError,
    PersonalExecutionService,
    _hash_key,
    _matches_order,
    _parse_contract,
    _utc,
)
from app.services.trading_calendar import ET, TradingCalendarService


def _require(ok: object, reason: str) -> None:
    if not ok:
        raise PersonalExecutionError(reason)


def _stamp(value: str) -> datetime:
    stamp = datetime.fromisoformat(value)
    _require(stamp.tzinfo, "FLOW_TIMESTAMP_MISSING_ZONE")
    return stamp.astimezone(UTC)


def _price(value) -> Decimal:
    result = Decimal(str(value))
    _require(result.is_finite() and result > 0, "FLOW_PRICE_INVALID")
    return result


def _fresh(now: datetime, stamp: datetime, seconds: float) -> bool:
    return 0 <= (now - stamp).total_seconds() < seconds


def _same_contract(left: str, right: str) -> bool:
    if left == right:
        return True
    try:
        return _parse_contract(left) == _parse_contract(right)
    except PersonalExecutionError:
        # A different stock holding, for example, has no option expiration.
        return False


async def _check_strategy_slot(session, svc, account_ref, chain, *, adding):
    # Locking the guild settings serializes this check with all buy reservations.
    # Only actual, scoped AXIS fills count. Independent chains must never net out.
    net = func.sum(
        case(
            (PersonalOrder.side == "BUY", PersonalOrder.filled_quantity),
            else_=-PersonalOrder.filled_quantity,
        )
    )
    open_chains = dict(
        (
            await session.execute(
                select(PersonalOrder.contract_key, net)
                .where(
                    *svc._order_scope(account_ref),
                    PersonalOrder.purpose.startswith("FLOW_", autoescape=True),
                    PersonalOrder.filled_quantity > 0,
                )
                .group_by(PersonalOrder.contract_key)
                .having(net != 0)
            )
        ).all()
    )
    legacy = await session.scalar(
        select(PersonalPosition.id)
        .where(
            PersonalPosition.guild_id == svc.guild_id,
            PersonalPosition.account_ref == account_ref,
            PersonalPosition.source != "MANUAL_MOOMOO",
            PersonalPosition.status.in_(ACTIVE_POSITION_STATUSES),
        )
        .limit(1)
    )
    _require(
        not legacy
        and (
            len(open_chains) == 1 and open_chains.get(chain, 0) > 0 if adding else not open_chains
        ),
        "FLOW_STRATEGY_POSITION_OPEN",
    )


def _check_open_orders(orders, *, contract: str | None = None) -> None:
    _require(
        all(
            o.status in {"FILLED", "CANCELLED", "REJECTED"}
            for o in orders
            if contract is None or _same_contract(o.contract_code, contract)
        ),
        "FLOW_OPEN_ORDER",
    )


async def _check_losses(session, svc, account_ref):
    guard = await daily_loss_guard(session, svc, account_ref, utc_now())
    _require(not guard.blocked, guard.reason or "FLOW_DAILY_LOSS_UNVERIFIED")


async def start_live_flow(
    svc: PersonalExecutionService,
    *,
    actor_user_id: int,
    panel_id: int,
    private_access: Callable[[], None],
) -> bool:
    """Owner action on the current panel. Arm future signals, never place an order here."""
    _require(actor_user_id and actor_user_id == svc.owner_user_id, "OWNER_ONLY")
    _require(
        svc.flow_only
        and svc.execution_mode is PersonalExecutionMode.LIVE
        and svc.broker_environment is PersonalBrokerEnvironment.REAL
        and getattr(svc.broker, "live_write_validated", False) is True,
        "FLOW_NOT_ARMED",
    )
    private_access()
    account = await svc.broker.read_account()
    orders = await svc.broker.read_orders()
    async with svc.database.session() as session:
        config = await session.get(GuildConfig, svc.guild_id, with_for_update=True)
        _require(
            panel_id and config and config.moomoo_panel_message_id == panel_id,
            "FLOW_STALE_PANEL",
        )
        setting = await session.get(PersonalExecutionSetting, svc.guild_id, with_for_update=True)
        _require(setting is not None, "FLOW_NOT_RECONCILED")
        svc._check_account(setting, account)
        _require(
            not setting.manual_position_sync_enabled
            and setting.follow_scope == PersonalFollowScope.OWNER_ONLY.value,
            "FLOW_NOT_ARMED",
        )
        if setting.flow_live_started_at is not None:
            _require(
                setting.auto_follow_enabled
                and setting.auto_risk_management_enabled
                and not setting.pause_new_entries
                and not setting.pause_auto_management
                and setting.updated_by == actor_user_id,
                "FLOW_CONTROLS_CHANGED",
            )
            return False
        # Never undo a later selective pause or resume management of an existing position.
        _require(
            not setting.auto_follow_enabled
            and not setting.auto_risk_management_enabled
            and setting.pause_new_entries
            and setting.pause_auto_management,
            "FLOW_CONTROLS_CHANGED",
        )
        _check_open_orders(orders)
        _require(
            not await session.scalar(
                select(PersonalOrder.id)
                .where(
                    *svc._order_scope(account.account_ref),
                    PersonalOrder.status.in_(ACTIVE_ORDER_STATUSES),
                )
                .limit(1)
            ),
            "FLOW_PENDING_ORDER",
        )
        await _check_strategy_slot(session, svc, account.account_ref, "", adding=False)
        await _check_losses(session, svc, account.account_ref)
        now = utc_now()
        _require(
            setting.last_reconciled_at
            and _fresh(now, _utc(setting.last_reconciled_at), 60)
            and _fresh(now, account.observed_at, svc.policy.max_quote_age_seconds),
            "FLOW_NOT_RECONCILED",
        )
        await svc._event(
            session,
            event_key=_hash_key("start-flow", svc.guild_id, account.account_ref, now),
            event_type="FLOW_LIVE_STARTED",
            payload={"size": setting.flow_size_mode},
        )
        private_access()
        setting.updated_by = actor_user_id
        setting.flow_live_started_at = now
        setting.auto_follow_enabled = setting.auto_risk_management_enabled = True
        setting.pause_new_entries = setting.pause_auto_management = False
        await session.commit()
        return True


def _validate(trade: dict, action: str, now: datetime) -> tuple[datetime, Decimal]:
    code = trade["code"]
    symbol, expiry, strike, side = _parse_contract(code)
    signal = trade["signal"]
    entry = _stamp(trade["entry_at"])
    stamp = _stamp(signal["ts"])
    day = now.astimezone(ET).date()
    _require(
        code.startswith("US.")
        and symbol == trade["symbol"]
        and side == signal["direction"]
        and expiry >= day
        and strike > 0
        and trade["contract"] == f"{symbol} {expiry:%m/%d} {float(strike):g}{side[0]}"
        and trade.get("entry_rule") == (ETF_RULE if symbol in LIVE_ETFS else EQUITY_RULE)
        and trade["plan"].get("policy") == PRIMARY
        and not any(
            trade.get(x)
            for x in (
                "proxy",
                "missed_entry",
                "etf_shadow",
                "opening_shadow",
                "demo",
                "replay",
                "test",
            )
        )
        and stamp.astimezone(ET).date() == entry.astimezone(ET).date() == day
        and stamp <= entry <= now,
        "FLOW_INELIGIBLE",
    )
    if action == "ENTRY":
        _require(
            symbol in live_symbols()
            and "reason" not in trade
            and not trade["plan"]["events"]
            and _fresh(now, stamp, 26),
            "FLOW_ENTRY_EXPIRED",
        )
        at, price = entry, trade["entry"]
    elif action == "EXIT":
        _require(
            trade.get("reason") in EXIT_LABELS
            and not trade.get("unpriced")
            and trade.get("exit_at"),
            "FLOW_UNPRICED_EXIT",
        )
        at, price = _stamp(trade["exit_at"]), trade["exit"]
    else:
        events = [e for e in trade["plan"]["events"] if e["action"] == action]
        _require(
            action in {"TP1", "TP2", "ADD"} and len(events) == 1 and "reason" not in trade,
            "FLOW_INVALID_ACTION",
        )
        event = events[0]
        _require(
            type(event["qty"]) is int and event["qty"] >= (1 if action == "ADD" else 0),
            "FLOW_LEVEL_ONLY",
        )
        at, price = _stamp(event["at"]), event["price"]
    _require(at >= entry and _fresh(now, at, MAX_SNAPSHOT_AGE.total_seconds()), "FLOW_EVENT_STALE")
    return at, _price(price)


def _owned_quantity(rows, orders, fills, code, position) -> tuple[int, Decimal]:
    """A connected chain of executions, never a submission or a net inventory guess."""
    _require(
        rows
        and position
        and not position.inventory_only
        and position.contract_code == code
        and position.quantity > 0,
        "FLOW_NO_OWNED_POSITION",
    )
    now = utc_now()
    sides = {
        "FLOW_ENTRY": "BUY",
        "FLOW_ADD": "BUY",
        "FLOW_TP1": "SELL",
        "FLOW_TP2": "SELL",
        "FLOW_EXIT": "SELL",
    }
    by_id = {r.broker_order_id: r for r in rows}
    _require(
        len(by_id) == len(rows)
        and len({r.purpose for r in rows}) == len(rows)
        and any(r.purpose == "FLOW_ENTRY" for r in rows)
        and all(
            r.broker_order_id
            and r.broker_contract_code == code
            and r.contract_key == rows[0].contract_key
            and r.axis_owned
            and sides.get(r.purpose) == r.side
            and r.limit_price > 0
            and r.created_at is not None
            and _utc(r.created_at) <= now
            for r in rows
        ),
        "FLOW_ORDER_UNVERIFIED",
    )
    # OpenD fill timestamps can be precise only to a whole second.
    starts = {oid: _utc(r.created_at).replace(microsecond=0) for oid, r in by_id.items()}
    start = min(starts.values())
    seen = set()
    hits = {oid: [] for oid in by_id}
    for f in fills:
        oid = f.broker_order_id
        if oid not in by_id and not _same_contract(f.contract_code, code):
            continue
        _require(f.executed_at.tzinfo, "FLOW_AMBIGUOUS_FILLS")
        at = _utc(f.executed_at)
        if at < start and oid not in by_id:
            continue
        _require(oid in by_id and f.contract_code == code, "FLOW_EXTERNAL_ACTIVITY")
        _require(
            f.broker_fill_id
            and f.broker_fill_id not in seen
            and starts[oid] <= at <= now
            and type(f.quantity) is int
            and f.quantity > 0
            and f.fill_price.is_finite()
            and f.fill_price > 0,
            "FLOW_AMBIGUOUS_FILLS",
        )
        seen.add(f.broker_fill_id)
        row = by_id[oid]
        _require(
            f.side == row.side
            and (
                f.fill_price <= row.limit_price
                if f.side == "BUY"
                else f.fill_price >= row.limit_price
            ),
            "FLOW_FILL_MISMATCH",
        )
        hits[oid].append(f)

    qty = 0
    spent = Decimal(0)
    last_execution = None
    reduced = False
    for row in sorted(rows, key=lambda r: _utc(r.created_at)):
        remote = [o for o in orders if o.broker_order_id == row.broker_order_id]
        _require(
            len(remote) == 1
            and _matches_order(row, remote[0])
            and remote[0].status in {"FILLED", "CANCELLED"}
            and row.status == remote[0].status
            and remote[0].updated_at <= now,
            "FLOW_ORDER_UNVERIFIED",
        )
        trades = hits[row.broker_order_id]
        done = sum(f.quantity for f in trades)
        _require(
            done == remote[0].filled_quantity == row.filled_quantity,
            "FLOW_FILL_MISMATCH",
        )
        if not done:
            _require(row.purpose != "FLOW_ENTRY", "FLOW_NO_OWNED_POSITION")
            continue
        total = sum(f.fill_price * f.quantity for f in trades)
        average = remote[0].average_fill_price
        # Allow half a mill of rounding on the displayed broker average. Cost
        # always uses exact executions, never a rounded average or sell credit.
        _require(
            average is not None
            and average.is_finite()
            and abs(total / done - average) <= Decimal("0.0005"),
            "FLOW_FILL_MISMATCH",
        )
        first = min(f.executed_at for f in trades)
        last = max(f.executed_at for f in trades)
        _require(
            (
                last_execution is None
                and row.purpose == "FLOW_ENTRY"
                or last_execution is not None
                and first > last_execution
            )
            and last <= remote[0].updated_at
            and not (reduced and row.side == "BUY"),
            "FLOW_FILL_SEQUENCE",
        )
        last_execution = last
        if row.side == "BUY":
            qty += done
            spent += total * 100
        else:
            reduced = True
            qty -= done
            _require(qty > 0, "FLOW_FILL_SEQUENCE")
    _require(qty == position.quantity == position.sellable_quantity, "FLOW_POSITION_MISMATCH")
    return qty, spent


def _take_profit_quantity(action: str, held: int, events: list[dict]) -> int:
    """Keep the strategy's reduction schedule, applied to verified personal inventory."""
    if action == "TP1":
        return held // 2
    # A direct jump to the second target includes the first reduction.
    previous = events[: next(i for i, event in enumerate(events) if event["action"] == "TP2")]
    base = 0 if any(e["action"] == "TP1" for e in previous) else held // 2
    return min(max(0, held - 1), base + 1)


class FlowExecution:
    def __init__(self, service: PersonalExecutionService, *, calendar=None):
        self.service = service
        self.calendar = calendar or TradingCalendarService()
        self._lock = asyncio.Lock()

    def _chain(self, account_ref, trade):
        svc = self.service
        return _hash_key(
            "flow531",
            svc.guild_id,
            account_ref,
            svc.execution_mode.value,
            svc.broker_environment.value,
            trade["code"],
            _stamp(trade["signal"]["ts"]),
        )

    async def _live_entry_id(self, session, trade):
        svc = self.service
        if svc.execution_mode is not PersonalExecutionMode.LIVE:
            return None
        setting = await session.get(PersonalExecutionSetting, svc.guild_id)
        if not setting or not setting.account_ref:
            return None
        return await session.scalar(
            select(PersonalOrder.id).where(
                *svc._order_scope(setting.account_ref),
                PersonalOrder.contract_key == self._chain(setting.account_ref, trade),
                PersonalOrder.purpose == "FLOW_ENTRY",
                (PersonalOrder.status.in_(ACTIVE_ORDER_STATUSES))
                | (PersonalOrder.filled_quantity > 0),
            )
        )

    async def has_live_entry(self, trade: dict) -> bool:
        """Don't abandon an owned position if Discord lost the entry receipt."""
        svc = self.service
        async with svc.database.session() as session:
            return bool(await self._live_entry_id(session, trade))

    def _block_key(self, trade, action, *, funds=False):
        svc = self.service
        return _hash_key(
            "flow-funds" if funds else "flow-block",
            svc.guild_id,
            trade.get("code"),
            trade["signal"]["ts"] if funds else trade.get("entry_at"),
            action,
            svc.execution_mode.value,
            svc.broker_environment.value,
        )

    async def report(self, trade, action, reason):
        svc = self.service
        funds = reason in {"FLOW_FUNDS_INSUFFICIENT", "FLOW_BROKER_FUNDS_REJECTED"}
        async with svc.database.session() as session:
            await svc._event(
                session,
                event_key=self._block_key(trade, action, funds=funds),
                event_type="FLOW_FUNDS_FAILED" if funds else "FLOW_CHECK_REQUIRED",
                order_id=await self._live_entry_id(session, trade) if action == "EXIT" else None,
                payload={
                    "contract": trade.get("code"),
                    "action": action,
                    "reason": reason,
                    "mode": svc.execution_mode.value,
                },
            )
            await session.commit()

    async def prepare(self, trade: dict, action: str, *, private_access: Callable[[], None]) -> str:
        async with self._lock:
            try:
                return await self._prepare(trade, action, private_access)
            except (PersonalExecutionError, PersonalBrokerError) as exc:
                if exc.code in {"FLOW_FUNDS_INSUFFICIENT", "FLOW_BROKER_FUNDS_REJECTED"}:
                    # Persist the decision before another delivery of the signal can enter.
                    await self.report(trade, action, exc.code)
                raise

    async def _prepare(self, trade, action, private_access):
        svc = self.service
        live = svc.execution_mode is PersonalExecutionMode.LIVE
        broker, policy = svc.broker, svc.policy
        private_access()
        now = utc_now()
        _require(
            self.calendar.is_market_open(now)
            and now.astimezone(ET).date() >= svc.production_start_date,
            "FLOW_NOT_IN_SESSION",
        )
        code = trade["code"]
        if action == "ENTRY":
            stamp, reference = _validate(trade, action, now)
            if live:
                _require(
                    trade.get("entry_timing") == "warning_v2"
                    and trade.get("etf_trigger") == trade["signal"]["ts"],
                    "FLOW_INELIGIBLE",
                )
        buying = action in {"ENTRY", "ADD"}
        purpose = "FLOW_" + action
        setting = await svc.ensure_settings()
        _require(setting.account_ref, "FLOW_NOT_RECONCILED")
        chain = self._chain(setting.account_ref, trade)
        key = _hash_key(chain, purpose)
        async with svc.database.session() as session:
            rows = list(
                await session.scalars(
                    select(PersonalOrder).where(
                        *svc._order_scope(setting.account_ref), PersonalOrder.contract_key == chain
                    )
                )
            )
            if any(r.idempotency_key == key for r in rows):
                return "IDEMPOTENT_REUSE"
            if buying and await session.scalar(
                select(PersonalExecutionEvent.id).where(
                    PersonalExecutionEvent.guild_id == svc.guild_id,
                    PersonalExecutionEvent.event_key == self._block_key(trade, action, funds=True),
                )
            ):
                return "IDEMPOTENT_REUSE"
            if action != "ENTRY":
                _require(any(r.purpose == "FLOW_ENTRY" for r in rows), "FLOW_NO_ENTRY")
                if not live:
                    # A dry decision has zero broker inventory, even when the model took profit.
                    return "DRY_RUN_NO_FILL"
            else:
                _require(not rows, "FLOW_ALREADY_ENTERED")
        if action != "ENTRY":
            stamp, reference = _validate(trade, action, now)
        self._controls(setting, buying, now)
        account = await broker.read_account()
        svc._check_account(setting, account)
        orders = await broker.read_orders()
        positions = await broker.read_positions()
        _check_open_orders(orders, contract=None if buying else code)
        held, spent = 0, Decimal(0)
        if action == "ENTRY":
            _require(
                not any(_same_contract(p.contract_code, code) for p in positions),
                "FLOW_CONTRACT_OCCUPIED",
            )
        else:
            matched = [p for p in positions if _same_contract(p.contract_code, code)]
            _require(len(matched) == 1, "FLOW_POSITION_UNAVAILABLE")
            fills = await broker.read_fills()
            if any(row.status in ACTIVE_ORDER_STATUSES for row in rows):
                # A fast TP/exit can precede the next background reconciliation.
                # Only reconcile this exact chain, then still require the individual fills.
                ids = {row.broker_order_id for row in rows}
                async with svc.database.session() as session:
                    verified: set[str] = set()
                    await svc._sync_orders(
                        session,
                        account.account_ref,
                        tuple(o for o in orders if o.broker_order_id in ids),
                        utc_now(),
                        broker_fills=fills,
                        verified_flow_ids=verified,
                        complete_snapshot=False,
                    )
                    await svc._sync_fills(
                        session,
                        account,
                        tuple(f for f in fills if f.broker_order_id in verified),
                        manual=False,
                        verified_flow_ids=verified,
                    )
                    await session.flush()
                    rows = list(
                        await session.scalars(
                            select(PersonalOrder).where(
                                *svc._order_scope(account.account_ref),
                                PersonalOrder.contract_key == chain,
                            )
                        )
                    )
                    await session.commit()
            held, spent = _owned_quantity(rows, orders, fills, code, matched[0])
        q = await broker.read_quote(code)
        _require(
            q.contract_code == code
            and q.observed_at.tzinfo
            and 0 < q.bid <= q.ask
            and q.spread_pct <= policy.max_bid_ask_spread_pct,
            "FLOW_QUOTE_UNSAFE",
        )
        limit = q.ask if buying else q.bid
        _require(limit == limit.quantize(Decimal("0.01")), "FLOW_INVALID_TICK")
        sizing = None
        entry_equity = None
        if buying:
            _require(q.ask <= policy.max_entry_price(reference), "MAX_CHASE_EXCEEDED")
            _require(
                (
                    policy.minimum_option_volume is None
                    or (q.volume or 0) >= policy.minimum_option_volume
                )
                and (
                    policy.minimum_open_interest is None
                    or (q.open_interest or 0) >= policy.minimum_open_interest
                ),
                "FLOW_LIQUIDITY",
            )
            _require(
                all(
                    v is not None and v.is_finite()
                    for v in (account.cash, account.equity, account.buying_power)
                ),
                "ACCOUNT_BUDGET_UNAVAILABLE",
            )
            available = min(account.cash, account.buying_power, account.equity - spent)
            _require(available > 0, "FLOW_FUNDS_INSUFFICIENT")
            if action == "ADD":
                _require(
                    len(rows) == 1
                    and rows[0].purpose == "FLOW_ENTRY"
                    and q.bid > matched[0].average_cost,
                    "FLOW_ADD_UNSAFE",
                )
                entry_equity = rows[0].flow_entry_equity
                _require(
                    rows[0].flow_size_mode and entry_equity and entry_equity > 0,
                    "FLOW_SIZE_UNAVAILABLE",
                )
                sizing = FlowSizeMode(rows[0].flow_size_mode)
                # _owned_quantity confirms actual fills, including partial fills then cancel.
                qty = sizing.add_quantity(limit, entry_equity, account.equity, held)
            else:
                sizing = FlowSizeMode(setting.flow_size_mode)
                entry_equity = account.equity.quantize(Decimal("0.01"), rounding=ROUND_DOWN)
                qty = sizing.entry_quantity(limit, entry_equity)
            model_qty = (
                trade["plan"]["qty"]
                if action == "ENTRY"
                else next(e["qty"] for e in trade["plan"]["events"] if e["action"] == "ADD")
            )
            _require(type(model_qty) is int and model_qty > 0, "FLOW_BAD_QUANTITY")
            _require(qty > 0, "BUDGET_BELOW_ONE_CONTRACT")
            # Never expand beyond the already screened signal size without fresh depth.
            qty = min(qty, q.ask_size if q.ask_size is not None else model_qty)
            _require(qty > 0, "FLOW_LIQUIDITY")
            # Size the whole intended purchase first. Do not quietly shrink it to fit cash.
            _require(limit * 100 * qty <= available, "FLOW_FUNDS_INSUFFICIENT")
            max_cash = await broker.max_cash_buy(code, limit)
            _require(type(max_cash) is int and max_cash >= 0, "FLOW_CASH_CHECK_UNAVAILABLE")
            _require(qty <= max_cash, "FLOW_FUNDS_INSUFFICIENT")
        elif action == "EXIT":
            qty = held
        else:
            qty = _take_profit_quantity(action, held, trade["plan"]["events"])
            if qty == 0:
                return "FLOW_RUNNER_ONLY"
        async with svc.database.session() as session:
            locked = await session.get(PersonalExecutionSetting, svc.guild_id, with_for_update=True)
            svc._check_account(locked, account)
            self._controls(locked, buying, utc_now())
            if action == "ENTRY":
                _require(locked.flow_size_mode == sizing.value, "FLOW_SIZE_CHANGED_DURING_ENTRY")
                if live:
                    _require(
                        _stamp(trade["signal"]["ts"]) > _utc(locked.flow_live_started_at),
                        "FLOW_BEFORE_START",
                    )
            if await session.scalar(
                select(PersonalOrder.id).where(PersonalOrder.idempotency_key == key)
            ):
                return "IDEMPOTENT_REUSE"
            pending = select(PersonalOrder.id).where(
                *svc._order_scope(account.account_ref),
                PersonalOrder.status.in_(ACTIVE_ORDER_STATUSES),
            )
            if not buying:
                pending = pending.where(PersonalOrder.broker_contract_code == code)
            _require(not await session.scalar(pending.limit(1)), "FLOW_PENDING_ORDER")
            if buying:
                if live:
                    await _check_losses(session, svc, account.account_ref)
                await _check_strategy_slot(
                    session, svc, account.account_ref, chain, adding=action == "ADD"
                )
            private_access()
            now = utc_now()
            _validate(trade, action, now)
            _require(
                _fresh(now, q.observed_at, policy.max_quote_age_seconds)
                and _fresh(now, account.observed_at, policy.max_quote_age_seconds)
                and self.calendar.is_market_open(now),
                "FLOW_STALE_SNAPSHOT",
            )
            order = PersonalOrder(
                guild_id=svc.guild_id,
                account_ref=account.account_ref,
                contract_key=chain,
                broker_contract_code=code,
                purpose=purpose,
                side="BUY" if buying else "SELL",
                execution_mode=svc.execution_mode.value,
                broker_environment=svc.broker_environment.value,
                idempotency_key=key,
                quantity=qty,
                flow_size_mode=sizing.value if sizing else None,
                flow_entry_equity=entry_equity,
                limit_price=limit,
                status="PENDING" if live else "DRY_RUN_VALIDATED",
                expires_at=stamp + MAX_SNAPSHOT_AGE if buying else None,
                axis_owned=True,
            )
            session.add(order)
            await session.flush()
            if not live:
                await svc._event(
                    session,
                    event_key="dry:" + key,
                    event_type="FLOW_DRY_RUN",
                    payload={
                        "contract": code,
                        "action": action,
                        "quantity": qty,
                        "size": sizing.value,
                        "limit": str(limit),
                        "mode": "仅校验，未下单",
                    },
                    order_id=order.id,
                )
            await session.commit()
        if not live:
            return "DRY_RUN_VALIDATED"

        # Commit the reservation before any external write. A timeout leaves PENDING
        # for manual reconciliation; never retry an ambiguous broker operation.
        attempted = False
        try:
            # A manual trade may have landed while checking depth and reserving the slot.
            fresh_orders = await broker.read_orders()
            _check_open_orders(fresh_orders, contract=None if buying else code)
            inventory = [
                p for p in await broker.read_positions() if _same_contract(p.contract_code, code)
            ]
            if action == "ENTRY":
                _require(not inventory, "FLOW_CONTRACT_OCCUPIED")
            else:
                _require(len(inventory) == 1, "FLOW_POSITION_UNAVAILABLE")
                _require(
                    _owned_quantity(
                        rows, fresh_orders, await broker.read_fills(), code, inventory[0]
                    )
                    == (held, spent)
                    and inventory[0].average_cost == matched[0].average_cost,
                    "FLOW_POSITION_MISMATCH",
                )
            async with svc.database.session() as session:
                locked = await session.get(
                    PersonalExecutionSetting, svc.guild_id, with_for_update=True
                )
                svc._check_account(locked, account)
                self._controls(locked, buying, utc_now())
                if buying:
                    await _check_losses(session, svc, account.account_ref)
                _require(
                    _utc(locked.flow_live_started_at) == _utc(setting.flow_live_started_at),
                    "FLOW_CONTROLS_CHANGED",
                )
                if action == "ENTRY" and locked.flow_size_mode != sizing.value:
                    # The reservation exists, but we have not yet contacted the broker.
                    saved = await session.get(PersonalOrder, order.id)
                    saved.status = "FAILED"
                    saved.last_error_code = "FLOW_SIZE_CHANGED_DURING_ENTRY"
                    saved.terminal_at = utc_now()
                    await session.commit()
                    return "FLOW_SIZE_CHANGED_DURING_ENTRY"
                private_access()
                now = utc_now()
                _validate(trade, action, now)
                _require(
                    _fresh(now, q.observed_at, policy.max_quote_age_seconds)
                    and _fresh(now, account.observed_at, policy.max_quote_age_seconds)
                    and self.calendar.is_market_open(now),
                    "FLOW_STALE_SNAPSHOT",
                )
                attempted = True
                ack = await broker.place_limit_order(
                    contract_code=code,
                    side=order.side,
                    quantity=qty,
                    limit_price=limit,
                    purpose=purpose,
                    idempotency_key=key,
                )
                _require(ack.broker_order_id, "FLOW_UNKNOWN_ACK")
                saved = await session.get(PersonalOrder, order.id)
                saved.broker_order_id = ack.broker_order_id
                saved.submitted_at = ack.submitted_at
                # Reconciliation, not the ACK, advances fills and inventory.
                saved.status = "SUBMITTED"
                await session.commit()
                return "SUBMITTED"
        except Exception as exc:
            if not attempted:
                reason = (
                    exc.code
                    if isinstance(exc, (PersonalExecutionError, PersonalBrokerError))
                    else "FLOW_PREFLIGHT_FAILED"
                )
                await svc._mark_order_failed(order.id, reason)
                raise
            if isinstance(exc, PersonalBrokerError) and (
                exc.code == "FLOW_BROKER_LOCKED"
                or (buying and exc.code == "FLOW_BROKER_FUNDS_REJECTED")
            ):
                # A definite pre-ack rejection is terminal. Ambiguous writes stay pending.
                await svc._mark_order_failed(order.id, exc.code)
                raise
            raise PersonalBrokerError("FLOW_RECONCILIATION_REQUIRED") from exc

    def _controls(self, setting, buying, now):
        _require(
            not setting.pause_auto_management and not (buying and setting.pause_new_entries),
            "FLOW_PAUSED",
        )
        if self.service.execution_mode is PersonalExecutionMode.LIVE:
            _require(
                self.service.flow_only
                and setting.flow_live_started_at
                and _utc(setting.flow_live_started_at) <= now
                and setting.auto_risk_management_enabled
                and (not buying or setting.auto_follow_enabled)
                and not setting.manual_position_sync_enabled
                and setting.updated_by == self.service.owner_user_id
                and setting.last_reconciled_at
                and _fresh(now, _utc(setting.last_reconciled_at), 60),
                "FLOW_NOT_ARMED",
            )
