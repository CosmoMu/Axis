"""Owner rehearsal. No external broker, Discord, deployment secrets or persistent DB."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.bot.cogs import flow
from app.config import ConfigurationError, Settings
from app.db.base import Base
from app.db.models import FlowSession, GuildConfig, PersonalFill, PersonalOrder
from app.db.session import Database
from app.domain.personal_execution import (
    PersonalBrokerEnvironment as Env,
)
from app.domain.personal_execution import (
    PersonalExecutionMode as Mode,
)
from app.domain.personal_execution import (
    PersonalExecutionPolicy,
    PersonalQuote,
)
from app.integrations.moomoo_personal_execution import (
    BrokerAccount,
    BrokerFill,
    BrokerOrder,
    BrokerOrderAck,
    BrokerPosition,
    PersonalBrokerError,
)
from app.services import flow_execution as fe
from app.services import personal_execution as pe
from app.services.flow import EQUITY_RULE, ETF_RULE, signal_data
from app.services.flow_plan import PRIMARY, premium_targets, start_plan
from app.services.flow_strategy import Signal
from app.services.trading_calendar import ET
from scripts.verify_paper_round_trip import check_scope

NOW = datetime(2026, 12, 22, 11, 3, 7, tzinfo=ET)
CODE = "US.SPY261223P725000"


def entry(symbol="SPY"):
    return dict(
        symbol=symbol,
        code=CODE.replace("SPY", symbol),
        entry_rule=ETF_RULE if symbol in {"SPY", "QQQ"} else EQUITY_RULE,
        contract=f"{symbol} 12/23 725P",
        entry_at=NOW.isoformat(),
        entry=1.0,
        entry_bid=0.99,
        signal=signal_data(
            Signal("trend", NOW.replace(second=0), "PUT", 726, 727, 724, 15, "突破")
        ),
        plan=start_plan(1.0, targets=premium_targets(D(1000)), policy=PRIMARY),
        rvol=1.9,
        etf_trigger=NOW.replace(second=0).isoformat(),
        entry_timing="warning_v2",
        breakout_level=726,
    )


@pytest_asyncio.fixture
async def desk(tmp_path, monkeypatch):
    db = Database(f"sqlite+aiosqlite:///{tmp_path / 'temporary.sqlite'}")
    async with db.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with db.session() as session:
        session.add(GuildConfig(guild_id=1))
        await session.commit()
    clock = [NOW.astimezone(UTC)]
    for module in (fe, pe):
        monkeypatch.setattr(module, "utc_now", lambda: clock[0])
    b = AsyncMock()
    b.live_write_validated = True
    b.execution_mode = Mode.DRY_RUN
    b.environment = Env.REAL
    b.read_account.side_effect = lambda: BrokerAccount("masked", D(2000), D(700), D(650), clock[0])
    b.read_quote.side_effect = lambda code: PersonalQuote(code, D("0.99"), D("1"), D("1"), clock[0])
    b.read_orders.return_value = ()
    b.read_positions.return_value = ()
    b.read_fills.return_value = ()
    b.max_cash_buy.return_value = 50

    def make():
        svc = pe.PersonalExecutionService(
            db,
            b,
            guild_id=1,
            owner_user_id=2,
            execution_mode=b.execution_mode,
            broker_environment=b.environment,
            policy=PersonalExecutionPolicy(),
            production_start_date=date(2026, 1, 1),
            flow_only=b.execution_mode is Mode.LIVE,
        )
        return fe.FlowExecution(svc)

    bridge = make()
    await bridge.service.reconcile()
    try:
        yield SimpleNamespace(db=db, b=b, clock=clock, bridge=bridge, make=make)
    finally:
        await db.dispose()


async def prepare(bridge, t, action="ENTRY"):
    return await bridge.prepare(t, action, private_access=lambda: None)


@pytest.mark.asyncio
@pytest.mark.parametrize("symbol", ["SPY", "QQQ", "MSFT"])
async def test_dry_531_no_writes_no_fill_replay_survives_restart(desk, symbol):
    t = entry(symbol)
    assert await prepare(desk.bridge, t) == "DRY_RUN_VALIDATED"
    assert await prepare(desk.make(), t) == "IDEMPOTENT_REUSE"
    t.update(reason="SL", exit_at=NOW.isoformat(), exit=0.7)
    assert await prepare(desk.bridge, t, "EXIT") == "DRY_RUN_NO_FILL"
    async with desk.db.session() as s:
        order = (await s.scalars(select(PersonalOrder))).one()
        assert order.quantity == 2 and order.filled_quantity == 0 and not order.broker_order_id
        assert order.purpose == "FLOW_ENTRY" and order.average_fill_price is None
        assert not await s.scalar(select(PersonalFill))
    desk.b.place_limit_order.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "patch",
    [
        {"entry_rule": "volume_cost_v1"},
        {"proxy": True},
        {"opening_shadow": True},
        {"etf_shadow": True},
        {"replay": True},
        {"test": True},
        {"missed_entry": True},
        {"symbol": "AMD"},
        {"code": "US.SPY261223C725000"},
        {"entry": 0.50},
        {"contract": "SPY 12/23 700P"},
        {"entry_at": (NOW + timedelta(seconds=1)).isoformat()},
    ],
)
async def test_reject_non_production_stale_shadow_wrong_contract_and_chase(desk, patch):
    with pytest.raises(pe.PersonalExecutionError):
        await prepare(desk.bridge, dict(entry(), **patch))
    desk.b.place_limit_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_guard_cash_freshness_position_private_access_and_pause(desk):
    t = entry()
    with pytest.raises(PermissionError):
        await desk.bridge.prepare(t, "ENTRY", private_access=MagicMock(side_effect=PermissionError))
    b = desk.b
    b.read_positions.return_value = (BrokerPosition(CODE, 1, 1, D(1), D(1), None),)
    with pytest.raises(pe.PersonalExecutionError, match="FLOW_CONTRACT_OCCUPIED"):
        await prepare(desk.bridge, t)
    b.read_positions.return_value = ()
    b.read_account.side_effect = None
    b.read_account.return_value = BrokerAccount("masked", D(2000), D(500), D(15), NOW)
    with pytest.raises(pe.PersonalExecutionError, match="FLOW_FUNDS_INSUFFICIENT"):
        await prepare(desk.bridge, t)
    b.read_account.return_value = BrokerAccount(
        "masked", D(2000), D(500), D(400), NOW - timedelta(seconds=40)
    )
    with pytest.raises(pe.PersonalExecutionError, match="STALE"):
        await prepare(desk.bridge, entry("QQQ"))
    await desk.bridge.service.update_toggle("pause_new_entries", actor_user_id=2)
    with pytest.raises(pe.PersonalExecutionError, match="PAUSED"):
        await prepare(desk.bridge, entry("MSFT"))
    desk.clock[0] += timedelta(minutes=1)
    with pytest.raises(pe.PersonalExecutionError, match="EXPIRED"):
        await prepare(desk.bridge, t)
    b.place_limit_order.assert_not_awaited()


async def offline_armed(desk):
    desk.b.execution_mode = Mode.LIVE
    bridge = desk.make()
    svc = bridge.service
    async with desk.db.session() as s:
        (await s.get(GuildConfig, 1)).moomoo_panel_message_id = 71
        await s.commit()
    desk.clock[0] -= timedelta(seconds=10)
    await svc.reconcile()
    assert await fe.start_live_flow(svc, actor_user_id=2, panel_id=71, private_access=lambda: None)
    desk.clock[0] += timedelta(seconds=10)
    return bridge


@pytest.mark.asyncio
async def test_old_confirmation_cannot_start_live_entry(desk):
    bridge = await offline_armed(desk)
    for payload in (
        dict(entry(), entry_timing="delayed"),
        dict(entry(), etf_trigger=(NOW - timedelta(minutes=3)).isoformat()),
    ):
        with pytest.raises(pe.PersonalExecutionError, match="FLOW_INELIGIBLE"):
            await prepare(bridge, payload)
    desk.b.place_limit_order.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked_at", [1, 2])
async def test_loss_lock_before_reservation_and_before_submission(desk, monkeypatch, blocked_at):
    bridge = await offline_armed(desk)
    allow = SimpleNamespace(blocked=False, reason=None)
    block = SimpleNamespace(blocked=True, reason="FLOW_DAILY_LOSS_LIMIT")
    monkeypatch.setattr(
        fe, "daily_loss_guard", AsyncMock(side_effect=[allow] * (blocked_at - 1) + [block])
    )
    with pytest.raises(pe.PersonalExecutionError, match="FLOW_DAILY_LOSS_LIMIT"):
        await prepare(bridge, entry())
    desk.b.place_limit_order.assert_not_awaited()
    assert not await bridge.has_live_entry(entry())


@pytest.mark.asyncio
async def test_unknown_ack_reserved_without_retry(desk):
    bridge = await offline_armed(desk)
    desk.b.place_limit_order.side_effect = TimeoutError
    with pytest.raises(PersonalBrokerError, match="RECONCILIATION_REQUIRED"):
        await prepare(bridge, entry())
    assert await desk.make().has_live_entry(entry())
    assert await prepare(desk.make(), entry()) == "IDEMPOTENT_REUSE"
    with pytest.raises(pe.PersonalExecutionError, match="PENDING"):
        await prepare(desk.make(), entry("MSFT"))
    desk.b.place_limit_order.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("fast", [True, False])
async def test_offline_ack_without_fill_then_exact_fills_add_tp_and_exit(desk, fast, monkeypatch):
    bridge = await offline_armed(desk)
    b = desk.b
    t = entry()
    held = 0

    async def acknowledge(**kw):
        return BrokerOrderAck("oid" + str(len(b.read_orders.return_value)), "FILLED", desk.clock[0])

    b.place_limit_order.side_effect = acknowledge
    for action, amount, bid, ask in [
        ("ENTRY", 2, "0.99", "1.00"),
        ("ADD", 1, "1.08", "1.09"),
        ("TP1", 1, "1.27", "1.28"),
        ("TP2", 1, "1.50", "1.51"),
        ("EXIT", 1, "1.38", "1.40"),
    ]:
        now = desk.clock[0]
        b.read_quote.side_effect = None
        b.read_quote.return_value = PersonalQuote(CODE, D(bid), D(ask), D(ask), now)
        if action == "EXIT":
            monkeypatch.setattr(
                fe,
                "daily_loss_guard",
                AsyncMock(return_value=SimpleNamespace(
                    blocked=True, reason="FLOW_DAILY_LOSS_LIMIT"
                )),
            )
            t.update(reason="TRAIL_SL", exit_at=now.isoformat(), exit=float(bid))
        elif action != "ENTRY":
            t["plan"]["events"].append(
                dict(
                    action=action,
                    at=now.isoformat(),
                    price=float(ask if action == "ADD" else bid),
                    qty=amount,
                )
            )
        assert await prepare(bridge, t, action) == "SUBMITTED"
        async with desk.db.session() as s:
            order = await s.scalar(
                select(PersonalOrder).where(PersonalOrder.purpose == "FLOW_" + action)
            )
            assert order.status == "SUBMITTED" and order.filled_quantity == 0
            assert order.quantity == amount
            assert order.side == ("BUY" if action in {"ENTRY", "ADD"} else "SELL")
            order.created_at = now
            await s.commit()
        desk.clock[0] += timedelta(seconds=1)
        when = desk.clock[0]
        remote = BrokerOrder(
            order.broker_order_id,
            CODE,
            order.side,
            amount,
            amount,
            order.limit_price,
            order.limit_price,
            "FILLED",
            f"AXIS-{order.purpose}-{order.idempotency_key[:12]}",
            when,
        )
        b.read_orders.return_value += (remote,)
        b.read_fills.return_value += (
            BrokerFill(
                "fill" + action,
                order.broker_order_id,
                CODE,
                order.side,
                amount,
                order.limit_price,
                when,
            ),
        )
        held += amount if order.side == "BUY" else -amount
        b.read_positions.return_value = (
            (BrokerPosition(CODE, held, held, D(1), D(bid), None),) if held else ()
        )
        if not fast or action == "EXIT":
            await bridge.service.reconcile()
        desk.clock[0] += timedelta(seconds=2)
    assert not held and b.place_limit_order.await_count == 5


@pytest.mark.asyncio
@pytest.mark.parametrize("live", [False, True])
async def test_publication_hook_runs_before_discord_and_keeps_private_data_out(
    desk, monkeypatch, live
):
    t = entry()
    if live:
        await offline_armed(desk)
        desk.b.place_limit_order.return_value = BrokerOrderAck(
            "private-order-id", "SUBMITTED", desk.clock[0]
        )
    async with desk.db.session() as s:
        s.add(
            FlowSession(
                guild_id=1,
                session_date=NOW.date(),
                payload={
                    "trades": [],
                    "trend": {"delivery": "channels", "trades": [t], "receipts": {}},
                },
            )
        )
        await s.commit()
    bot = MagicMock()
    bot.get_guild.return_value = SimpleNamespace(id=1, owner_id=2, unavailable=False)
    monkeypatch.setattr(flow, "private_channel", MagicMock())
    monkeypatch.setattr(flow, "private_room", MagicMock())
    calls = []

    async def deliver(channel, card, **kwargs):
        async with desk.db.session() as s:
            order = await s.scalar(select(PersonalOrder))
            assert order.status == ("SUBMITTED" if live else "DRY_RUN_VALIDATED")
            assert order.filled_quantity == 0 and order.average_fill_price is None
        assert "private-order-id" not in str(card.to_dict())
        assert "参考价" in card.footer.text
        assert "masked" not in str(card.to_dict()) and "FLOW_ENTRY" not in str(card.to_dict())
        calls.append(card.title)
        return SimpleNamespace(id=71)

    monkeypatch.setattr(flow, "deliver", deliver)
    for _ in range(2):
        cog = flow.FlowCog(
            bot,
            desk.db,
            dict(guild_id=1),
            MagicMock(),
            trend_enabled=True,
            personal_flow=desk.make(),
        )
        await cog.publish(NOW.date(), {}, NOW, dashboard=False)
    assert len(calls) == 1
    assert desk.b.place_limit_order.await_count == int(live)


@pytest.mark.asyncio
async def test_live_start_only_by_owner_on_current_panel_after_reset(desk):
    from app.bot.personal_execution_cards import personal_control_embed
    from app.bot.views.personal_execution_views import PersonalExecutionControlView

    async with desk.db.session() as s:
        (await s.get(GuildConfig, 1)).moomoo_panel_message_id = 71
        await s.commit()
    for name in ("auto_follow_enabled", "auto_risk_management_enabled"):
        await desk.bridge.service.update_toggle(name, actor_user_id=2)
    desk.b.execution_mode = Mode.LIVE
    bridge = desk.make()
    svc = bridge.service
    await svc.reconcile()
    status = await svc.status()
    assert status.pause_new_entries and status.pause_auto_management
    assert not status.auto_follow_enabled and not status.auto_risk_management_enabled
    assert "待本人启动" in personal_control_embed(status).description
    view = PersonalExecutionControlView(SimpleNamespace(service=svc))
    view.sync_start_button(status)
    assert not view.start_button.disabled
    assert view.is_persistent() and len(view.to_components()) == 5
    with pytest.raises(pe.PersonalExecutionError, match="FLOW_START_REQUIRED"):
        await svc.update_toggle("auto_follow_enabled", actor_user_id=2)
    with pytest.raises(pe.PersonalExecutionError, match="FLOW_PAUSED"):
        await prepare(bridge, entry())
    for user, panel, reason in ((3, 71, "OWNER_ONLY"), (2, 70, "STALE_PANEL")):
        with pytest.raises(pe.PersonalExecutionError, match=reason):
            await fe.start_live_flow(
                svc, actor_user_id=user, panel_id=panel, private_access=lambda: None
            )
    opts = dict(actor_user_id=2, panel_id=71, private_access=lambda: None)
    with pytest.raises(PermissionError):
        await fe.start_live_flow(
            svc, **{**opts, "private_access": MagicMock(side_effect=[None, PermissionError])}
        )
    assert not (await svc.status()).flow_live_started_at
    desk.b.read_orders.return_value = (SimpleNamespace(status="SUBMITTED"),)
    with pytest.raises(pe.PersonalExecutionError, match="FLOW_OPEN_ORDER"):
        await fe.start_live_flow(svc, **opts)
    desk.b.read_orders.return_value = ()
    desk.b.live_write_validated = False
    with pytest.raises(pe.PersonalExecutionError, match="FLOW_NOT_ARMED"):
        await fe.start_live_flow(svc, **opts)
    desk.b.live_write_validated = True
    assert await fe.start_live_flow(svc, **opts)
    assert not await fe.start_live_flow(svc, **opts)
    status = await desk.make().service.status()
    assert status.flow_live_started_at and status.auto_follow_enabled
    assert status.auto_risk_management_enabled and not status.pause_new_entries
    assert not status.pause_auto_management
    view.sync_start_button(status)
    assert view.start_button.disabled
    with pytest.raises(pe.PersonalExecutionError, match="FLOW_BEFORE_START"):
        await prepare(bridge, entry())
    await svc.update_toggle("pause_new_entries", actor_user_id=2)
    with pytest.raises(pe.PersonalExecutionError, match="FLOW_CONTROLS_CHANGED"):
        await fe.start_live_flow(svc, **opts)
    assert (await svc.status()).pause_new_entries
    desk.b.execution_mode = Mode.DRY_RUN
    await desk.make().service.reconcile()
    desk.b.execution_mode = Mode.LIVE
    await svc.reconcile()
    assert not (await svc.status()).flow_live_started_at
    desk.b.place_limit_order.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["manual", "pending", "privacy", "locked"])
async def test_live_preflight_fails_without_duplicate_or_stranded_reservation(desk, change):
    bridge = await offline_armed(desk)
    acl = MagicMock()
    if change == "manual":
        desk.b.read_positions.side_effect = [(), (BrokerPosition(CODE, 1, 1, D(1), D(1), None),)]
    elif change == "pending":
        desk.b.read_orders.side_effect = [(), (SimpleNamespace(status="PENDING"),)]
    elif change == "privacy":
        acl.side_effect = [None, None, PermissionError]
    else:
        desk.b.place_limit_order.side_effect = PersonalBrokerError("FLOW_BROKER_LOCKED")
    with pytest.raises((pe.PersonalExecutionError, PersonalBrokerError, PermissionError)):
        await bridge.prepare(entry(), "ENTRY", private_access=acl)
    async with desk.db.session() as session:
        order = (await session.scalars(select(PersonalOrder))).one()
        assert order.status == "FAILED" and not order.broker_order_id and order.terminal_at
    assert not await bridge.has_live_entry(entry())
    assert await prepare(bridge, entry()) == "IDEMPOTENT_REUSE"
    assert desk.b.place_limit_order.await_count == int(change == "locked")


def test_paper_tool_and_live_mirror_locks(tmp_path, monkeypatch):
    monkeypatch.setenv("DISCORD_GUILD_ID", "1")
    monkeypatch.setenv("DISCORD_OWNER_USER_ID", "2")
    cfg = replace(
        Settings.load(tmp_path),
        personal_moomoo_account_id="111",
        personal_simulate_account_id="222",
        personal_moomoo_security_firm="FUTUCA",
        personal_execution_mode=Mode.DRY_RUN,
        personal_broker_environment=Env.SIMULATE,
        personal_auto_trading_enabled=False,
        personal_execution_enabled=True,
        personal_flow_enabled=True,
        moomoo_activity_mirror_enabled=True,
        flow_simulation_enabled=True,
        flow_trend_enabled=True,
        moomoo_host="127.0.0.1",
    )
    assert check_scope(cfg, CODE) == 222
    for patch in (
        dict(personal_broker_environment=Env.REAL),
        dict(personal_auto_trading_enabled=True),
        dict(personal_simulate_account_id="111"),
        dict(moomoo_host="remote.host"),
    ):
        with pytest.raises((PersonalBrokerError, ConfigurationError)):
            check_scope(replace(cfg, **patch), CODE)
    live = replace(
        cfg,
        personal_broker_environment=Env.REAL,
        personal_execution_mode=Mode.LIVE,
        personal_dry_run_validated=True,
        personal_auto_trading_enabled=True,
        moomoo_activity_account_ids=("555",),
    )
    with pytest.raises(ConfigurationError, match="私密成交"):
        live.assert_personal_execution_safety()


@pytest.mark.asyncio
async def test_flow_only_panel_cannot_switch_sources_or_trade_manual_positions(desk):
    from app.bot.personal_execution_cards import personal_control_embed
    from app.bot.views.personal_execution_views import PersonalExecutionControlView

    svc = desk.bridge.service
    svc.flow_only = True
    view = PersonalExecutionControlView(SimpleNamespace(service=svc))
    assert all(
        "manual-sync" not in b.custom_id and ":scope:" not in b.custom_id for b in view.children
    )
    with pytest.raises(pe.PersonalExecutionError, match="FLOW_MANUAL_POSITION_DISABLED"):
        await svc.update_toggle("manual_position_sync_enabled", actor_user_id=2)
    with pytest.raises(pe.PersonalExecutionError, match="FLOW_LEGACY_DISABLED"):
        await svc.prepare_publication(None, published_entry=D(1), actor_user_id=2)
    with pytest.raises(pe.PersonalExecutionError, match="FLOW_FIXED_SCOPE"):
        await svc.cycle_follow_scope(actor_user_id=2)
    desk.b.read_positions.return_value = (BrokerPosition(CODE, 2, 2, D(1), D("1.3"), None),)
    assert (await svc.positions())[0].return_pct == D(30)
    panel = personal_control_embed(await svc.status())
    assert "不会下单" in panel.description and "masked" not in str(panel.to_dict())
    await svc.evaluate_positions()
    desk.b.place_limit_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_panel_refresh_never_drives_broker_polling_or_shows_stale_balance(desk):
    svc = desk.bridge.service
    svc.flow_only = True
    desk.b.read_account.reset_mock()
    assert (await svc.status()).connected
    assert (await svc.status()).account_equity == D(2000)
    desk.clock[0] += timedelta(minutes=1)
    assert (await svc.status()).account_equity is None
    desk.b.read_account.assert_not_awaited()


@pytest.mark.parametrize(
    "preset,price,nav,amount",
    [
        ("USD_200", "1.06", 1000, 2),
        ("USD_200", "1.50", 1000, 2),
        ("USD_200", "1.51", 1000, 1),
        ("USD_200", "3.00", 1000, 1),
        ("USD_200", "3.01", 1000, 0),
        ("USD_500", "1.06", 1000, 4),
        ("USD_500", "1", 1000, 5),
        ("PCT_5", "1.06", 2000, 0),
        ("PCT_10", "1", 2000, 2),
        ("PCT_20", "1", 2000, 4),
        ("PCT_20", "1", 999, 1),
    ],
)
def test_personal_size_entry(preset, price, nav, amount):
    assert pe.FlowSizeMode(preset).entry_quantity(D(price), D(nav)) == amount


@pytest.mark.parametrize("mode", list(pe.FlowSizeMode))
@pytest.mark.parametrize("filled,allowed", [(0, 0), (1, 1), (2, 1), (3, 2), (4, 2), (5, 3)])
def test_add_cap_counts_actual_initial_fills_rounded_up(mode, filled, allowed):
    assert mode.add_quantity(D("0.55"), D(5000), D(5000), filled) == allowed


def test_add_also_respects_tranche_and_funds():
    m = pe.FlowSizeMode
    assert m.USD_200.add_quantity(D("1.06"), D(3000), D(3000), 3) == 1
    assert m.USD_200.add_quantity(D("2.01"), D(3000), D(3000), 1) == 0
    assert m.USD_500.add_quantity(D("1.06"), D(3000), D(3000), 3) == 2
    for a, b in ((D(1999), D(3000)), (D(3000), D(1999))):
        assert m.PCT_10.add_quantity(D(1), a, b, 4) == 1


@pytest.mark.parametrize(
    "mode,qty", [("USD_200", 2), ("USD_500", 5), ("PCT_5", 1), ("PCT_10", 2), ("PCT_20", 4)]
)
@pytest.mark.asyncio
async def test_personal_preset_owner_only_durable_and_independent_of_reference(desk, mode, qty):
    svc = desk.bridge.service
    svc.flow_only = True
    assert (await svc.status()).flow_size_mode == "USD_200"
    with pytest.raises(pe.PersonalExecutionError, match="OWNER_ONLY"):
        await svc.set_flow_size(mode, actor_user_id=999)
    with pytest.raises(pe.PersonalExecutionError, match="SIZE_INVALID"):
        await svc.set_flow_size("PCT_50", actor_user_id=2)
    await svc.set_flow_size(mode, actor_user_id=2)
    await svc.set_flow_size(mode, actor_user_id=2)
    bridge = desk.make()
    bridge.service.flow_only = True
    assert (await bridge.service.status()).flow_size_mode == mode
    desk.b.read_quote.side_effect = lambda code: PersonalQuote(
        code, D("0.99"), D("1"), D("1"), desk.clock[0], ask_size=20
    )
    assert await prepare(bridge, entry()) == "DRY_RUN_VALIDATED"
    async with desk.db.session() as s:
        row = (await s.scalars(select(PersonalOrder))).one()
        assert (row.flow_size_mode, row.flow_entry_equity, row.quantity) == (mode, D(2000), qty)
        changes = await s.scalars(
            select(pe.PersonalExecutionEvent).where(
                pe.PersonalExecutionEvent.event_type == "FLOW_SIZE_CHANGED"
            )
        )
        assert len(changes.all()) == int(mode != "USD_200")
    desk.b.place_limit_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_switch_while_reading_price_cannot_use_stale_size(desk):
    svc = desk.bridge.service
    svc.flow_only = True
    await svc.set_flow_size("USD_500", actor_user_id=2)

    async def quote(code):
        await svc.set_flow_size("USD_200", actor_user_id=2)
        return PersonalQuote(code, D("0.99"), D("1"), D("1"), desk.clock[0], ask_size=20)

    desk.b.read_quote.side_effect = quote
    with pytest.raises(pe.PersonalExecutionError, match="FLOW_SIZE_CHANGED_DURING_ENTRY"):
        await prepare(desk.bridge, entry())
    async with desk.db.session() as s:
        assert not await s.scalar(select(PersonalOrder))
    desk.b.place_limit_order.assert_not_awaited()


@pytest.mark.parametrize("size,qty", [(1, 1), (None, 3)])
@pytest.mark.asyncio
async def test_larger_preset_requires_book_depth(desk, size, qty):
    svc = desk.bridge.service
    svc.flow_only = True
    await svc.set_flow_size("USD_500", actor_user_id=2)
    desk.b.read_quote.side_effect = lambda code: PersonalQuote(
        code, D("0.99"), D("1"), D("1"), desk.clock[0], ask_size=size
    )
    await prepare(desk.bridge, entry())
    async with desk.db.session() as s:
        assert (await s.scalars(select(PersonalOrder))).one().quantity == qty


@pytest.mark.parametrize("qty,first,second,jump", [(1, 0, 0, 0), (2, 1, 0, 1), (5, 2, 1, 3)])
def test_actual_inventory_drives_reductions_not_reference_size(qty, first, second, jump):
    t = entry()
    events = t["plan"]["events"]
    for action in ("TP1", "TP2"):
        events.append(dict(action=action, at=NOW.isoformat(), qty=0, price=1.50))
        fe._validate(t, action, NOW)
    assert fe._take_profit_quantity("TP1", qty, events) == first
    assert fe._take_profit_quantity("TP2", qty - first, events) == second
    assert fe._take_profit_quantity("TP2", qty, events[1:]) == jump


@pytest.mark.asyncio
@pytest.mark.parametrize("filled,expected", [(1, 1), (2, 1), (3, 2), (5, 3)])
async def test_add_reuses_entry_preset_and_filled_quantity_after_cancel_or_restart(
    desk, filled, expected
):
    bridge = await offline_armed(desk)
    bridge.service.flow_only = True
    await bridge.service.set_flow_size("USD_500", actor_user_id=2)
    t, b = entry(), desk.b
    b.read_quote.side_effect = lambda code: PersonalQuote(
        code, D("0.99"), D("1"), D("1"), desk.clock[0], ask_size=10
    )
    b.place_limit_order.return_value = BrokerOrderAck("entry", "SUBMITTED", desk.clock[0])
    assert await prepare(bridge, t) == "SUBMITTED"
    async with desk.db.session() as s:
        order = (await s.scalars(select(PersonalOrder))).one()
        assert order.quantity == 5
        order.created_at = desk.clock[0]
        await s.commit()
    desk.clock[0] += timedelta(seconds=1)
    b.read_orders.return_value = (
        BrokerOrder(
            "entry",
            CODE,
            "BUY",
            5,
            filled,
            D(1),
            D(1),
            "CANCELLED" if filled < 5 else "FILLED",
            f"AXIS-FLOW_ENTRY-{order.idempotency_key[:12]}",
            desk.clock[0],
        ),
    )
    b.read_fills.return_value = (
        BrokerFill("fill", "entry", CODE, "BUY", filled, D(1), desk.clock[0]),
    )
    b.read_positions.return_value = (
        BrokerPosition(CODE, filled, filled, D(1), D("1.08"), None),
        BrokerPosition("US.MSFT", 1, 1, D(10), D(9), None),
    )
    await bridge.service.set_flow_size("PCT_5", actor_user_id=2)
    desk.clock[0] += timedelta(seconds=1)
    restarted = desk.make()
    restarted.service.flow_only = True
    b.place_limit_order.return_value = BrokerOrderAck("add", "SUBMITTED", desk.clock[0])
    b.read_quote.side_effect = lambda code: PersonalQuote(
        code, D("1.08"), D("1.09"), D("1.08"), desk.clock[0], ask_size=10
    )
    t["plan"]["events"].append(dict(action="ADD", qty=2, price=1.09, at=desk.clock[0].isoformat()))
    assert await prepare(restarted, t, "ADD") == "SUBMITTED"
    assert b.place_limit_order.await_args.kwargs["quantity"] == expected
    assert await prepare(restarted, t, "ADD") == "IDEMPOTENT_REUSE"
    assert b.place_limit_order.await_count == 2


@pytest.mark.asyncio
async def test_existing_unrelated_manual_holding_ok_same_option_isolated(desk):
    other = BrokerPosition("US.SPY261223P726000", 2, 2, D(1), D(1), None)
    desk.b.read_positions.return_value = (other,)
    assert await prepare(desk.bridge, entry()) == "DRY_RUN_VALIDATED"
    assert (await desk.bridge.service.ensure_settings()).flow_size_mode == "USD_200"
    desk.b.read_positions.return_value = (
        other,
        replace(other, contract_code="US.MSFT261223P00725000"),
    )
    with pytest.raises(pe.PersonalExecutionError, match="FLOW_CONTRACT_OCCUPIED"):
        await prepare(desk.make(), entry("MSFT"))
    desk.b.place_limit_order.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("closed", [True, False])
async def test_strategy_slot_tracks_fills_separately_from_unrelated_holdings(desk, closed):
    bridge = await offline_armed(desk)
    b = desk.b
    b.place_limit_order.return_value = BrokerOrderAck("oid", "SUBMITTED", desk.clock[0])
    assert await prepare(bridge, entry()) == "SUBMITTED"
    async with desk.db.session() as s:
        order = (await s.scalars(select(PersonalOrder))).one()
        order.status = "FILLED"
        order.filled_quantity = 2
        order.average_fill_price = D(1)
        order.created_at = desk.clock[0]
        exit_order = PersonalOrder(
            guild_id=1,
            account_ref=order.account_ref,
            contract_key=order.contract_key,
            broker_contract_code=CODE,
            purpose="FLOW_EXIT",
            side="SELL",
            execution_mode=order.execution_mode,
            broker_environment=order.broker_environment,
            idempotency_key="other-key",
            broker_order_id="exit-id",
            average_fill_price=D(1),
            created_at=desk.clock[0],
            quantity=2,
            filled_quantity=2 if closed else 1,
            limit_price=D(1),
            status="FILLED" if closed else "CANCELLED",
            axis_owned=True,
        )
        s.add(exit_order)
        await s.flush()
        for leg in (order, exit_order):
            s.add(
                PersonalFill(
                    guild_id=1,
                    personal_order_id=leg.id,
                    account_ref=leg.account_ref,
                    broker_fill_id=f"fill-{leg.side}",
                    contract_key=CODE,
                    side=leg.side,
                    quantity=leg.filled_quantity,
                    fill_price=D(1),
                    cash_amount=100 * leg.filled_quantity,
                    execution_source="AXIS",
                    executed_at=desk.clock[0],
                )
            )
            desk.clock[0] += timedelta(seconds=1)
        await s.commit()
    b.place_limit_order.return_value = BrokerOrderAck("oid2", "SUBMITTED", desk.clock[0])
    b.read_positions.return_value = (BrokerPosition("US.AAPL", 1, 1, D(1), D(1), None),)
    if closed:
        assert await prepare(desk.make(), entry("QQQ")) == "SUBMITTED"
    else:
        with pytest.raises(pe.PersonalExecutionError, match="FLOW_STRATEGY_POSITION_OPEN"):
            await prepare(desk.make(), entry("QQQ"))
        b.place_limit_order.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cash,power,nav,max_buy",
    [
        (211, 800, 1000, 10),
        (500, 211, 1000, 10),
        (500, 500, 211, 10),
        (500, 500, 1000, 1),
        (500, 500, 1000, 0),
        (0, 500, 1000, 1),
    ],
)
async def test_insufficient_cash_skips_entire_plan_and_emits_one_private_failure(
    desk, cash, power, nav, max_buy
):
    t = entry()
    t["entry"] = 1.06
    b = desk.b
    b.read_account.side_effect = lambda: BrokerAccount(
        "masked", D(nav), D(power), D(cash), desk.clock[0]
    )
    b.read_quote.side_effect = lambda code: PersonalQuote(
        code, D("1.05"), D("1.06"), D("1.06"), desk.clock[0], ask_size=4
    )
    b.max_cash_buy.return_value = max_buy
    with pytest.raises(pe.PersonalExecutionError, match="FLOW_FUNDS_INSUFFICIENT"):
        await prepare(desk.bridge, t)
    b.read_account.side_effect = lambda: BrokerAccount(
        "masked", D(1000), D(900), D(800), desk.clock[0]
    )
    b.max_cash_buy.return_value = 10
    assert await prepare(desk.make(), t) == "IDEMPOTENT_REUSE"
    events = [
        e for e in await desk.bridge.service.pending_events() if e.event_type == "FLOW_FUNDS_FAILED"
    ]
    assert len(events) == 1 and events[0].payload["mode"] == "DRY_RUN"
    assert "masked" not in str(events[0].payload)
    async with desk.db.session() as s:
        assert not await s.scalar(select(PersonalOrder))
    b.place_limit_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_explicit_broker_insufficient_cash_rejection_is_terminal(desk):
    bridge = await offline_armed(desk)
    desk.b.place_limit_order.side_effect = PersonalBrokerError("FLOW_BROKER_FUNDS_REJECTED")
    with pytest.raises(PersonalBrokerError, match="FLOW_BROKER_FUNDS_REJECTED"):
        await prepare(bridge, entry())
    assert await prepare(bridge, entry()) == "IDEMPOTENT_REUSE"
    async with desk.db.session() as s:
        order = (await s.scalars(select(PersonalOrder))).one()
        assert order.status == "FAILED" and not order.filled_quantity
    desk.b.place_limit_order.assert_awaited_once()


@pytest.mark.asyncio
async def test_delayed_funds_rejection_uses_the_private_funds_event(desk):
    bridge = await offline_armed(desk)
    b = desk.b
    b.place_limit_order.return_value = BrokerOrderAck("rejected", "SUBMITTED", desk.clock[0])
    await prepare(bridge, entry())
    async with desk.db.session() as s:
        order = (await s.scalars(select(PersonalOrder))).one()
    b.read_orders.return_value = (
        BrokerOrder(
            "rejected",
            CODE,
            "BUY",
            2,
            0,
            D("1"),
            None,
            "REJECTED",
            f"AXIS-FLOW_ENTRY-{order.idempotency_key[:12]}",
            desk.clock[0],
            funds_rejected=True,
        ),
    )
    await bridge.service.reconcile()
    await bridge.service.reconcile()
    failed = [
        e for e in await bridge.service.pending_events() if e.event_type == "FLOW_FUNDS_FAILED"
    ]
    assert len(failed) == 1 and failed[0].payload["reason"] == "FLOW_BROKER_FUNDS_REJECTED"
