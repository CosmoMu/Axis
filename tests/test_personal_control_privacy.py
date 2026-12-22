"""Offline Discord ACL, stale control and duplicate-delivery checks."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import discord
import pytest
import pytest_asyncio
from discord.ext import tasks

from app.bot.cogs.personal_execution import PersonalExecutionCog
from app.bot.personal_execution_cards import personal_control_embed
from app.services.personal_execution import PersonalExecutionStatus

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def room(monkeypatch):
    monkeypatch.setattr(tasks.Loop, "start", lambda self: None)
    bot = MagicMock()
    bot.is_ready.return_value = True
    guild = MagicMock(id=10, owner_id=11, unavailable=False)
    bot.get_guild.return_value = guild
    bot.user.id = guild.me.id = 12
    manager, bot_role, other = MagicMock(id=13), MagicMock(id=14), MagicMock(id=15)
    bot_role.is_bot_managed.return_value = True
    bot_role.tags.bot_id = 12
    guild.roles = [manager, bot_role, other]
    guild.me.roles = [bot_role]
    guild.get_role.side_effect = {role.id: role for role in guild.roles}.get
    channel = MagicMock(spec=discord.TextChannel, id=20, guild=guild)
    channel.name = "💹・交易控制"
    channel.category_id = 21
    guild.get_channel.return_value = channel
    channel.overwrites = {
        MagicMock(id=11): discord.PermissionOverwrite(view_channel=True),
        bot_role: discord.PermissionOverwrite(view_channel=True),
        manager: discord.PermissionOverwrite(view_channel=False),
    }
    permissions = {role: discord.Permissions.none() for role in guild.roles}
    permissions[bot_role] = permissions[guild.me] = discord.Permissions(
        view_channel=True, send_messages=True, read_message_history=True, embed_links=True
    )
    channel.permissions_for.side_effect = permissions.get
    ids = dict(
        guild_id=10,
        categories=dict(lab=21, members=22),
        channels=dict(moomoo_trading=20),
        roles=dict(manager=13, bot=14),
    )
    service = AsyncMock()
    service.database = MagicMock()
    config = SimpleNamespace(moomoo_panel_message_id=30)
    session = AsyncMock()
    session.get.return_value = config
    service.database.session.return_value.__aenter__.return_value = session
    service.status.return_value = PersonalExecutionStatus(
        connected=True,
        execution_mode="DRY_RUN",
        broker_environment="SIMULATE",
        auto_follow_enabled=False,
        follow_scope="OWNER_ONLY",
        manual_position_sync_enabled=False,
        auto_risk_management_enabled=False,
        pause_new_entries=True,
        pause_auto_management=True,
        account_equity=None,
        buying_power=None,
        active_positions=0,
        active_orders=0,
        last_reconciled_at=None,
    )
    message = MagicMock(spec=discord.Message, id=30, webhook_id=None, channel=channel)
    message.author.id = 12
    message.embeds = [personal_control_embed(service.status.return_value)]
    channel.send.return_value = channel.fetch_message.return_value = message
    channel.history.return_value.__aiter__.return_value = []
    interaction = MagicMock(guild_id=10, channel_id=20, message=message)
    interaction.user.id = 11
    interaction.response = AsyncMock()
    interaction.followup = AsyncMock()
    cog = PersonalExecutionCog(
        bot,
        service=service,
        discord_ids=ids,
        guild_id=10,
        channel_id=20,
        owner_user_id=11,
        reconcile_seconds=30,
    )
    yield SimpleNamespace(
        cog=cog,
        bot=bot,
        guild=guild,
        subject=interaction,
        channel=channel,
        service=service,
        session=session,
        config=config,
        message=message,
        manager=manager,
        other=other,
        bot_role=bot_role,
        permissions=permissions,
    )
    cog.cog_unload()


@pytest.mark.parametrize(
    "case",
    [
        "owner_changed",
        "manager_admin",
        "new_admin",
        "member_allow",
        "role_allow",
        "missing_guild",
        "missing_manager",
        "offline",
        "unavailable",
        "unverified_bot",
        "other_bot",
        "bot_cannot_read",
        "unknown_permissions",
        "wrong_category",
        "wrong_channel",
        "wrong_name",
        "wrong_guild",
    ],
)
async def test_all_sensitive_paths_fail_closed(room, case):
    r = room
    assert r.cog._channel() is r.channel
    assert await r.cog.authorize(r.subject)
    match case:
        case "owner_changed":
            r.guild.owner_id += 1
        case "manager_admin":
            r.permissions[r.manager] = discord.Permissions.all()
        case "new_admin":
            r.permissions[r.other] = discord.Permissions.all()
        case "member_allow":
            r.channel.overwrites[MagicMock(id=40)] = discord.PermissionOverwrite(view_channel=True)
        case "role_allow":
            r.channel.overwrites[r.other] = discord.PermissionOverwrite(view_channel=True)
        case "missing_guild":
            r.bot.get_guild.return_value = None
        case "missing_manager":
            r.guild.get_role.side_effect = {14: r.bot_role}.get
        case "offline":
            r.bot.is_ready.return_value = False
        case "unavailable":
            r.guild.unavailable = True
        case "unverified_bot":
            r.bot_role.is_bot_managed.return_value = False
        case "other_bot":
            r.bot_role.tags.bot_id = 42
        case "bot_cannot_read":
            r.permissions[r.guild.me].read_message_history = False
        case "unknown_permissions":
            r.channel.permissions_for.side_effect = RuntimeError("cannot read ACL")
        case "wrong_category":
            r.channel.category_id = 22
        case "wrong_channel":
            r.channel.id += 1
        case "wrong_name":
            r.channel.name = "💰・真实账户记录"
        case "wrong_guild":
            r.guild.id += 1
    for call in (r.cog.refresh_panel, r.cog._dispatch_events, r.cog._send_daily_summary):
        with pytest.raises(PermissionError):
            await call()
    for button in r.cog._view.children:
        await button.callback(r.subject)
    await r.cog._view.on_error(r.subject, RuntimeError("sensitive"), None)
    r.subject.response.defer.assert_not_awaited()
    r.subject.response.send_message.assert_not_awaited()
    r.subject.followup.send.assert_not_awaited()
    r.subject.user.send.assert_not_called()
    r.service.status.assert_not_awaited()
    r.service.update_toggle.assert_not_awaited()
    r.service.reconcile.assert_not_awaited()
    r.service.mark_event_notified.assert_not_awaited()
    r.service.mark_daily_summary_published.assert_not_awaited()
    r.channel.send.assert_not_awaited()
    r.message.edit.assert_not_awaited()
    r.bot.fetch_channel.assert_not_called()


@pytest.mark.parametrize(
    "case", ["dm", "manager", "other_guild", "other_channel", "stale", "webhook", "forged", "db"]
)
async def test_only_current_bot_panel_accepts_owner(room, case):
    r = room
    match case:
        case "dm":
            r.subject.guild_id = None
        case "manager":
            r.subject.user.id = 13
        case "other_guild":
            r.subject.guild_id = 999
        case "other_channel":
            r.subject.channel_id = 999
        case "stale":
            r.config.moomoo_panel_message_id += 1
        case "webhook":
            r.message.webhook_id = 999
        case "forged":
            r.message.author.id = 999
        case "db":
            r.session.get.side_effect = RuntimeError("unavailable")
    assert not await r.cog.authorize(r.subject)
    await r.cog._view.auto_follow(r.subject)
    r.subject.response.defer.assert_not_awaited()
    r.service.update_toggle.assert_not_awaited()


async def test_channel_opened_while_fetching_message_blocks_edit(room):
    async def expose(*args):
        room.permissions[room.manager] = discord.Permissions.all()
        return room.message

    room.channel.fetch_message.side_effect = expose
    with pytest.raises(PermissionError):
        await room.cog.refresh_panel()
    room.message.edit.assert_not_awaited()
    room.channel.send.assert_not_awaited()


async def test_channel_opened_between_receipts_does_not_ack_second(room):
    records = [SimpleNamespace(id=uuid4(), event_type="TEST", payload={}) for _ in range(2)]
    room.service.pending_events.return_value = records

    async def expose(*args):
        room.permissions[room.manager] = discord.Permissions.all()

    room.service.mark_event_notified.side_effect = expose
    with pytest.raises(PermissionError):
        await room.cog._dispatch_events()
    room.channel.send.assert_awaited_once()
    assert room.channel.send.await_args.kwargs["nonce"] == records[0].id.hex[:24]
    room.service.mark_event_notified.assert_awaited_once_with(records[0].id)


async def test_channel_opened_during_summary_fails_closed_without_stopping_loop(room):
    async def expose(*args):
        room.permissions[room.manager] = discord.Permissions.all()
        return (
            uuid4(),
            dict(
                session_date="2026-01-05",
                execution_mode="DRY_RUN",
                fills=0,
                active_positions=0,
                realized_pnl="0",
            ),
            False,
        )

    room.service.daily_summary.side_effect = expose
    await room.cog.daily_summary_loop()
    room.channel.send.assert_not_awaited()
    room.service.mark_daily_summary_published.assert_not_awaited()


async def test_channel_opened_during_defer_blocks_state_change(room):
    async def expose(**kwargs):
        room.permissions[room.manager] = discord.Permissions.all()

    room.subject.response.defer.side_effect = expose
    await room.cog._view.auto_follow(room.subject)
    room.service.update_toggle.assert_not_awaited()
    room.subject.followup.send.assert_not_awaited()


async def test_channel_opened_during_positions_read_blocks_reply(room):
    async def expose():
        room.permissions[room.manager] = discord.Permissions.all()
        return ()

    room.service.positions.side_effect = expose
    await room.cog._view.positions(room.subject)
    room.service.positions.assert_awaited_once()
    room.subject.followup.send.assert_not_awaited()


async def test_persistent_compact_buttons_reply_only_to_verified_owner(room):
    view = room.cog._view
    rows = view.to_components()
    assert view.is_persistent()
    assert [len(row["components"]) for row in rows] == [3, 3, 2, 3]
    assert len({button.custom_id for button in view.children}) == 11
    assert all(len(button.label) <= 5 for button in view.children)
    room.service.positions.return_value = ()
    await view.positions(room.subject)
    room.subject.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    room.subject.followup.send.assert_awaited_once()
    assert room.subject.followup.send.await_args.kwargs["ephemeral"]
    room.channel.send.assert_not_awaited()


async def test_concurrent_startup_and_refresh_only_create_one_panel(room):
    room.config.moomoo_panel_message_id = None
    await asyncio.gather(room.cog.refresh_panel(), room.cog.refresh_panel())
    room.channel.send.assert_awaited_once()
    room.session.commit.assert_awaited_once()
    assert room.config.moomoo_panel_message_id == room.message.id
    room.message.edit.assert_awaited_once()
    assert room.message.edit.await_args.kwargs["view"] is room.cog._view
    room.bot.add_view.assert_not_called()


async def test_restart_recovers_uncommitted_panel(room):
    room.config.moomoo_panel_message_id = None
    room.channel.history.return_value.__aiter__.return_value = [room.message]
    await room.cog.refresh_panel()
    room.channel.send.assert_not_awaited()
    assert room.config.moomoo_panel_message_id == room.message.id
    room.message.edit.assert_awaited_once()


@pytest.mark.parametrize("code", [10003, 50001, 10008])
async def test_only_confirmed_message_deletion_allows_replacement(room, code):
    status = 403 if code == 50001 else 404
    cls = discord.Forbidden if status == 403 else discord.NotFound
    room.channel.fetch_message.side_effect = cls(
        SimpleNamespace(status=status, reason="test"), {"code": code}
    )
    if code == 10008:
        room.channel.send.return_value = SimpleNamespace(id=31)
        await room.cog.refresh_panel()
        room.channel.send.assert_awaited_once()
        assert room.config.moomoo_panel_message_id == 31
    else:
        with pytest.raises(discord.HTTPException):
            await room.cog.refresh_panel()
        room.channel.send.assert_not_awaited()
    room.message.edit.assert_not_awaited()


async def test_wrong_saved_message_is_never_overwritten(room):
    room.message.embeds = [discord.Embed(title="Unrelated post")]
    with pytest.raises(PermissionError):
        await room.cog.refresh_panel()
    room.message.edit.assert_not_awaited()
    room.channel.send.assert_not_awaited()


async def test_first_healthy_reconcile_recovers_after_restart_and_coalesces_refreshes(room):
    alerts = AsyncMock()
    room.bot.get_cog.return_value = alerts
    room.service.pending_events.return_value = ()
    assert await room.cog.reconcile_now()
    assert await room.cog.reconcile_now()
    room.service.reconcile.assert_awaited_once()
    alerts.report_recovery.assert_awaited_once_with(
        service="Moomoo Personal Execution",
        error_type="MOOMOO_PERSONAL_RECONCILIATION_FAILED",
        affected="Owner-only personal execution",
    )
    alerts.report_failure.assert_not_awaited()
    room.cog._last_success = float("-inf")
    assert await room.cog.reconcile_now()
    alerts.report_recovery.assert_awaited_once()


async def test_chinese_panel_reuses_english_panel_and_help_is_private(room):
    from app.bot.personal_execution_cards import LEGACY_TITLE, PANEL_TITLE

    room.message.embeds = [discord.Embed(title=LEGACY_TITLE)]
    await room.cog.refresh_panel()
    room.channel.send.assert_not_awaited()
    current = room.message.edit.await_args.kwargs["embed"]
    assert current.title == PANEL_TITLE and "只读验收" in current.description
    assert "DRY_RUN" not in str(current.to_dict())
    await room.cog._view.help(room.subject)
    reply = room.subject.followup.send.await_args.kwargs
    assert reply["ephemeral"] and "使用说明" in reply["embed"].title
    assert "不会撤销" in str(reply["embed"].to_dict())


async def test_chinese_event_fields_hide_internal_codes_and_account(room):
    from app.bot.personal_execution_cards import event_embed

    for reason in ("FLOW_ACCOUNT_NOT_FLAT", "PRIVATE_VENDOR_ERROR"):
        card = event_embed(
            "FLOW_CHECK_REQUIRED",
            dict(contract="US.SPY261223P725000", action="ENTRY", mode="DRY_RUN", reason=reason),
        )
        assert "SPY 12/23 725 看跌" in card.description and "开仓" in card.description
        assert "未下单" in card.description and reason not in str(card.to_dict())
    card = event_embed("CONTROL_TOGGLE_CHANGED", dict(control="pause_new_entries", enabled=True))
    assert "暂停开仓 · 开启" in card.description


def another_message(room, mid, *, panel=False):
    msg = MagicMock(
        spec=discord.Message, id=mid, channel=room.channel, guild=room.guild, webhook_id=None
    )
    msg.flags.ephemeral = False
    msg.author.id = 12 if panel else 11
    msg.embeds = room.message.embeds if panel else []
    return msg


async def test_move_to_bottom_commit_first_without_deleting_notifications(room):
    item = another_message(room, 31)
    new = another_message(room, 32, panel=True)
    room.channel.history.return_value.__aiter__.return_value = [item, room.message]
    room.channel.send.return_value = new

    async def delete():
        room.session.commit.assert_awaited_once()
        assert room.config.moomoo_panel_message_id == new.id

    room.message.delete.side_effect = delete
    await room.cog.refresh_panel()
    room.message.delete.assert_awaited_once()
    item.delete.assert_not_awaited()
    assert not await room.cog.authorize(room.subject)
    room.channel.history.return_value.__aiter__.return_value = [new, item]
    await room.cog.refresh_panel()
    room.channel.send.assert_awaited_once()
    new.edit.assert_awaited_once()


async def test_lost_response_recovers_newest_only_never_removes_user_copy(room):
    new = another_message(room, 32, panel=True)
    other = another_message(room, 31)
    other.embeds = room.message.embeds
    room.channel.history.return_value.__aiter__.return_value = [new, other, room.message]
    await room.cog.refresh_panel()
    assert room.config.moomoo_panel_message_id == 32
    room.channel.send.assert_not_awaited()
    room.message.delete.assert_awaited_once()
    other.delete.assert_not_awaited()
    await room.cog.on_message(new)
    assert room.cog._panel_move is None


@pytest.mark.parametrize("fault", ["commit", "send"])
async def test_failure_keeps_previous_panel(room, fault):
    item = another_message(room, 31)
    room.channel.history.return_value.__aiter__.return_value = [item, room.message]
    room.channel.send.return_value = another_message(room, 32, panel=True)
    if fault == "commit":
        room.session.commit.side_effect = RuntimeError("db")
    else:
        room.channel.send.side_effect = TimeoutError()
    with pytest.raises((TimeoutError, RuntimeError)):
        await room.cog.refresh_panel()
    room.message.delete.assert_not_awaited()
    item.delete.assert_not_awaited()


async def test_member_channel_traffic_ignored_private_user_burst_coalesces(room):
    room.cog.refresh_panel = AsyncMock()
    other = another_message(room, 39)
    other.channel = MagicMock(id=99)
    await room.cog.on_message(other)
    private = another_message(room, 41)
    private.flags.ephemeral = True
    await room.cog.on_message(private)
    assert room.cog._panel_move is None
    for i in range(42, 47):
        await room.cog.on_message(another_message(room, i))
    await room.cog._panel_move
    room.cog.refresh_panel.assert_awaited_once()


async def test_owner_private_size_menu_has_five_presets_and_rejects_stale_controls(room):
    from dataclasses import replace

    from app.bot.views.personal_execution_views import PersonalExecutionControlView

    room.service.flow_only = True
    view = PersonalExecutionControlView(room.cog)
    menu = view.children[-1]
    assert view.is_persistent() and menu.row == 4 and len(view.to_components()) == 5
    assert [o.value for o in menu.options] == ["USD_200", "USD_500", "PCT_5", "PCT_10", "PCT_20"]
    room.service.status.return_value = replace(
        room.service.status.return_value, flow_only=True, flow_size_mode="PCT_20"
    )
    room.subject.data = {"values": ["PCT_20"]}
    room.subject.user.id = 999
    await menu.callback(room.subject)
    room.subject.user.id = 11
    room.config.moomoo_panel_message_id = 31
    await menu.callback(room.subject)
    room.service.set_flow_size.assert_not_awaited()
    room.config.moomoo_panel_message_id = 30
    await menu.callback(room.subject)
    room.service.set_flow_size.assert_awaited_once_with("PCT_20", actor_user_id=11)
    assert room.subject.followup.send.await_args.kwargs["ephemeral"]
    card = room.message.edit.await_args.kwargs["embed"]
    text = str(card.to_dict())
    assert "20%" in text and "一半" in text and "止盈止损" in text and "不会下单" in text


def _funds_event(mode="DRY_RUN"):
    return SimpleNamespace(
        id=uuid4(),
        event_type="FLOW_FUNDS_FAILED",
        payload=dict(
            contract="US.SPY261223P725000",
            action="ENTRY",
            mode=mode,
            reason="FLOW_FUNDS_INSUFFICIENT",
        ),
    )


def _account_room(room):
    account = MagicMock(spec=discord.TextChannel, id=23, guild=room.guild)
    account.name = "💰・真实账户记录"
    account.category_id = room.cog.discord_ids["categories"]["members"]
    account.overwrites = room.channel.overwrites.copy()
    account.permissions_for.side_effect = room.permissions.get
    room.cog.discord_ids["channels"]["one_k_challenge"] = account.id
    room.guild.get_channel.side_effect = {account.id: account, room.channel.id: room.channel}.get
    return account


@pytest.mark.parametrize("mode", ["DRY_RUN", "LIVE"])
async def test_funds_failure_only_notifies_private_account_after_delivery(room, mode):
    account = _account_room(room)
    event = _funds_event(mode)
    room.service.pending_events.return_value = [event]

    async def delivered(**kwargs):
        room.service.mark_event_notified.assert_not_awaited()
        return MagicMock(spec=discord.Message, channel=account)

    account.send.side_effect = delivered
    await room.cog._dispatch_events()
    room.channel.send.assert_not_awaited()
    account.send.assert_awaited_once()
    kwargs = account.send.await_args.kwargs
    text = str(kwargs["embed"].to_dict())
    assert "资金不足" in text
    assert "SPY 12/23 725 看跌" in text and "开仓" in text
    assert "FLOW_FUNDS" not in text and mode not in text
    if mode == "LIVE":
        assert "只读" not in text
    else:
        assert "未下单" in text
    assert kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()
    assert kwargs["nonce"] == event.id.hex[:24]
    room.service.mark_event_notified.assert_awaited_once_with(event.id)


@pytest.mark.parametrize(
    "failure",
    [
        "missing_channel",
        "missing_mapping",
        "permission_read_failed",
        "manager_visible",
        "member_visible",
        "wrong_category",
        "access_changed",
    ],
)
async def test_funds_failed_account_acl_never_redirects_or_marks_notified(room, failure):
    account = _account_room(room)
    event = _funds_event()
    room.service.pending_events.return_value = [event]
    match failure:
        case "missing_channel":
            room.guild.get_channel.side_effect = {room.channel.id: room.channel}.get
        case "missing_mapping":
            del room.cog.discord_ids["channels"]["one_k_challenge"]
        case "permission_read_failed":
            account.permissions_for.side_effect = RuntimeError("ACL unavailable")
        case "manager_visible":
            account.permissions_for.side_effect = {
                **room.permissions, room.manager: discord.Permissions.all()
            }.get
        case "member_visible":
            account.overwrites[MagicMock(id=99)] = discord.PermissionOverwrite(view_channel=True)
        case "wrong_category":
            account.category_id = room.channel.category_id
        case "access_changed":
            async def expose_before_delivery():
                account.overwrites[room.other] = discord.PermissionOverwrite(view_channel=True)
                return [event]

            room.service.pending_events.side_effect = expose_before_delivery

    assert room.cog._channel() is room.channel
    with pytest.raises(PermissionError):
        await room.cog._dispatch_events()
    account.send.assert_not_awaited()
    room.channel.send.assert_not_awaited()
    room.bot.get_channel.assert_not_called()
    room.bot.fetch_channel.assert_not_called()
    room.bot.get_user.assert_not_called()
    room.bot.fetch_user.assert_not_called()
    room.service.mark_event_notified.assert_not_awaited()


async def test_funds_failure_rechecks_account_between_events(room):
    account = _account_room(room)
    first, second = _funds_event(), _funds_event()
    room.service.pending_events.return_value = [first, second]

    async def open_account_channel(*args):
        account.overwrites[room.manager] = discord.PermissionOverwrite(view_channel=True)

    room.service.mark_event_notified.side_effect = open_account_channel
    with pytest.raises(PermissionError):
        await room.cog._dispatch_events()
    account.send.assert_awaited_once()
    assert account.send.await_args.kwargs["nonce"] == first.id.hex[:24]
    room.channel.send.assert_not_awaited()
    room.service.mark_event_notified.assert_awaited_once_with(first.id)


async def test_funds_failure_timeout_retries_same_account_without_false_ack(room):
    account = _account_room(room)
    event = _funds_event()
    room.service.pending_events.return_value = [event]
    account.send.side_effect = TimeoutError()
    with pytest.raises(TimeoutError):
        await room.cog._dispatch_events()
    room.service.mark_event_notified.assert_not_awaited()
    account.send.side_effect = None
    await room.cog._dispatch_events()
    nonces = [item.kwargs["nonce"] for item in account.send.await_args_list]
    assert nonces == [event.id.hex[:24]] * 2
    room.channel.send.assert_not_awaited()
    room.service.mark_event_notified.assert_awaited_once_with(event.id)


async def test_live_broker_rejection_distinct_from_read_only_and_control_events(room):
    account = _account_room(room)
    rejected = _funds_event("LIVE")
    rejected.payload["reason"] = "FLOW_BROKER_FUNDS_REJECTED"
    control = SimpleNamespace(
        id=uuid4(),
        event_type="CONTROL_TOGGLE_CHANGED",
        payload=dict(control="pause_new_entries", enabled=True),
    )
    room.service.pending_events.return_value = [rejected, control]
    await room.cog._dispatch_events()
    account.send.assert_awaited_once()
    text = str(account.send.await_args.kwargs["embed"].to_dict())
    assert "资金不足" in text and "拒绝委托" in text
    assert "只读" not in text and "未下单" not in text
    room.channel.send.assert_awaited_once()
    assert room.channel.send.await_args.kwargs["nonce"] == control.id.hex[:24]
    assert [call.args[0] for call in room.service.mark_event_notified.await_args_list] == [
        rejected.id,
        control.id,
    ]
