from __future__ import annotations

import logging
from typing import Any

import discord
from discord.ext import commands

from app.bot.cogs.analysis_pipeline import AnalysisPipelineCog
from app.bot.cogs.card_review import CardReviewCog
from app.bot.cogs.card_testing import CardTestingCog
from app.bot.cogs.daily_results_review import DailyResultsReviewCog
from app.bot.cogs.daily_summary import DailySummaryCog
from app.bot.cogs.draft_worker import DraftWorkerCog
from app.bot.cogs.flow import FlowCog
from app.bot.cogs.general_control import GeneralControlCog
from app.bot.cogs.gex_explorer import GexExplorerCog
from app.bot.cogs.manager_control import ManagerControlCog
from app.bot.cogs.moomoo_activity import MoomooActivityCog
from app.bot.cogs.newcomer_access import NewcomerAccessCog
from app.bot.cogs.payment_webhook import PaymentWebhookCog
from app.bot.cogs.personal_execution import PersonalExecutionCog
from app.bot.cogs.research import ResearchCog
from app.bot.cogs.short_term_tracking import ShortTermTrackingCog
from app.bot.cogs.signal_input import SignalInputCog
from app.bot.cogs.stock_analyst import StockAnalystCog
from app.bot.cogs.swing_tracking import SwingTrackingCog
from app.bot.cogs.system_alerts import SystemAlertsCog
from app.bot.flow_premarket import PremarketPlan
from app.bot.intents import axis_intents
from app.bot.position_watch import PositionWatch
from app.config import ConfigurationError, Settings
from app.domain.public_identity import PublicIdentityPolicy
from app.integrations.flow_quotes import FlowQuotes
from app.integrations.spy_close_quotes import SpyCloseQuotes
from app.integrations.stripe_gateway import StripeGateway
from app.market_intelligence.research_engine.service import ResearchService
from app.market_intelligence.trade_plan import SwingLeapsTradePlanService
from app.services.analysis_pipeline import AnalysisPipelineService
from app.services.card_review import CardReviewService
from app.services.daily_results_review import DailyResultsReviewService
from app.services.daily_summary import DailySummaryService
from app.services.draft_generation import DraftGenerationService
from app.services.flow_execution import FlowExecution
from app.services.gex_explorer import GexExplorerService
from app.services.membership_access import (
    MembershipAccessService,
    MembershipAcknowledgementService,
    MembershipPriceCatalog,
)
from app.services.membership_management import MembershipManagementService
from app.services.membership_stripe import MembershipStripeService
from app.services.mentor_management import MentorManagementService
from app.services.moomoo_activity import MoomooActivityService
from app.services.newcomer_access import NewcomerAccessService, NewcomerRiskScanner
from app.services.official_results import OfficialResultsService
from app.services.personal_execution import PersonalExecutionService
from app.services.short_term_tracking import MarketTrackingService
from app.services.signal_input import SignalInputService
from app.services.stock_analyst import StockAnalystQueryService
from app.services.swing_tracking import SwingTrackingService
from app.services.system_alerts import SystemAlertService
from app.services.trade_publication import TradePublicationService

logger = logging.getLogger(__name__)


def _required_snowflake(section: dict[str, Any], key: str) -> int:
    value = section.get(key)
    if not isinstance(value, int) or value <= 0:
        raise ConfigurationError(f"Discord ID 文件缺少有效的 {key} ID。")
    return value


class AxisBot(commands.Bot):
    def __init__(
        self,
        *,
        settings: Settings,
        discord_ids: dict[str, Any],
        signal_input_service: SignalInputService,
        draft_generation_service: DraftGenerationService | None,
        card_review_service: CardReviewService,
        trade_publication_service: TradePublicationService,
        short_term_tracking_service: MarketTrackingService,
        swing_tracking_service: SwingTrackingService,
        mentor_service: MentorManagementService,
        membership_service: MembershipManagementService,
        membership_access_service: MembershipAccessService,
        membership_acknowledgements: MembershipAcknowledgementService,
        membership_price_catalog: MembershipPriceCatalog,
        membership_stripe_service: MembershipStripeService,
        stripe_gateway: StripeGateway | None,
        public_identity: PublicIdentityPolicy,
        system_alert_service: SystemAlertService,
        newcomer_access_service: NewcomerAccessService,
        newcomer_risk_scanner: NewcomerRiskScanner,
        results_service: OfficialResultsService,
        analysis_service: AnalysisPipelineService | None,
        daily_summary_service: DailySummaryService | None,
        daily_results_review_service: DailyResultsReviewService | None,
        swing_leaps_trade_plan_service: SwingLeapsTradePlanService | None,
        personal_execution_service: PersonalExecutionService | None,
        moomoo_activity_service: MoomooActivityService | None,
        gex_explorer_service: GexExplorerService | None,
        stock_analyst_service: StockAnalystQueryService | None,
        research_service: ResearchService | None,
    ) -> None:
        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=axis_intents(),
            help_command=None,
        )
        roles = discord_ids.get("roles")
        channels = discord_ids.get("channels")
        if not isinstance(roles, dict) or not isinstance(channels, dict):
            raise ConfigurationError("Discord ID 文件缺少 roles 或 channels。")
        self._flow_cog = None
        if settings.flow_simulation_enabled:
            if discord_ids.get("guild_id") != settings.discord_guild_id:
                raise ConfigurationError("FLOW 服务器 ID 不匹配。")
            feed = FlowQuotes(settings.moomoo_host, settings.moomoo_port)
            spy_close = None
            premarket = None
            if settings.flow_trend_enabled:
                premarket = PremarketPlan(
                    self,
                    signal_input_service.database,
                    discord_ids,
                    settings.moomoo_host,
                    settings.moomoo_port,
                )
                spy_close = SpyCloseQuotes(
                    settings.moomoo_host,
                    settings.moomoo_port,
                    reserve_snapshot=lambda: feed.reserve_background_snapshot(timeout=1),
                )
            self._flow_cog = FlowCog(
                self,
                signal_input_service.database,
                discord_ids,
                feed,
                spy_close=spy_close,
                premarket=premarket,
                trend_enabled=settings.flow_trend_enabled,
                opening_enabled=True,
                etf_enabled=settings.flow_trend_enabled,
                multi_only=True,
                early_entry=True,
                personal_flow=(
                    FlowExecution(personal_execution_service)
                    if personal_execution_service is not None and settings.personal_flow_enabled
                    else None
                ),
                reference_equity_usd=settings.flow_reference_equity_usd,
            )
        self._legacy_alerts = all(
            channels.get(k) for k in ("short_term_alerts", "swing_alerts", "leaps_alerts")
        )
        self._signal_cog = SignalInputCog(
            self,
            service=signal_input_service,
            guild_id=settings.discord_guild_id,
            channel_id=_required_snowflake(channels, "signal_input"),
            manager_role_id=_required_snowflake(roles, "manager"),
            owner_user_id=settings.discord_owner_user_id,
            draft_processing_enabled=draft_generation_service is not None,
        )
        self._draft_worker_cog = (
            DraftWorkerCog(self, service=draft_generation_service)
            if draft_generation_service is not None
            else None
        )
        self._card_review_cog = CardReviewCog(
            self,
            service=card_review_service,
            publication_service=trade_publication_service,
            tracking_service=short_term_tracking_service,
            swing_tracking_service=swing_tracking_service,
            trade_plan_service=swing_leaps_trade_plan_service,
            personal_execution_service=(
                None if settings.personal_flow_enabled else personal_execution_service
            ),
            guild_id=settings.discord_guild_id,
            channel_id=_required_snowflake(channels, "card_review"),
            manager_role_id=_required_snowflake(roles, "manager"),
            member_role_id=_required_snowflake(roles, "member"),
            owner_user_id=settings.discord_owner_user_id,
        )
        self._manager_control_cog = ManagerControlCog(
            self,
            guild_id=settings.discord_guild_id,
            owner_user_id=settings.discord_owner_user_id,
            manager_role_id=_required_snowflake(roles, "manager"),
            member_role_id=_required_snowflake(roles, "member"),
            mentor_channel_id=_required_snowflake(channels, "mentor_control"),
            member_channel_id=_required_snowflake(channels, "member_control"),
            member_lounge_channel_id=_required_snowflake(channels, "member_chat"),
            manual_alerts_channel_id=_required_snowflake(channels, "manual_alerts"),
            mentor_service=mentor_service,
            membership_service=membership_service,
            results_service=results_service,
            publish_individual_results=not settings.results_review_enabled,
        )
        self._newcomer_access_cog = NewcomerAccessCog(
            self,
            guild_id=settings.discord_guild_id,
            owner_user_id=settings.discord_owner_user_id,
            manager_role_id=_required_snowflake(roles, "manager"),
            member_role_id=_required_snowflake(roles, "member"),
            newcomer_role_id=_required_snowflake(roles, "newcomer"),
            join_review_channel_id=_required_snowflake(channels, "join_review"),
            lobby_channel_id=_required_snowflake(channels, "lobby"),
            member_lounge_channel_id=_required_snowflake(channels, "member_chat"),
            manual_alerts_channel_id=_required_snowflake(channels, "manual_alerts"),
            system_alerts_channel_id=_required_snowflake(channels, "system_alerts"),
            service=newcomer_access_service,
            access_service=membership_access_service,
            risk_scanner=newcomer_risk_scanner,
            expect_member_role_change=self._manager_control_cog.expect_member_role_change,
            free_trial_trading_days=settings.new_member_free_trial_trading_days,
        )
        results_channel_id = _required_snowflake(channels, "official_results")
        self._general_control_cog = GeneralControlCog(
            self,
            guild_id=settings.discord_guild_id,
            welcome_channel_id=_required_snowflake(channels, "welcome"),
            subscriptions_channel_id=_required_snowflake(channels, "subscriptions"),
            results_channel_id=results_channel_id,
            lobby_channel_id=_required_snowflake(channels, "lobby"),
            member_wins_channel_id=_required_snowflake(channels, "member_wins"),
            member_chat_channel_id=_required_snowflake(channels, "member_chat"),
            access_service=membership_access_service,
            acknowledgements=membership_acknowledgements,
            price_catalog=membership_price_catalog,
            stripe_service=membership_stripe_service,
            public_identity=public_identity,
            newcomer_controller=self._newcomer_access_cog,
            sync_role=self._manager_control_cog.sync_member_role,
            free_trial_enabled=settings.new_member_free_trial_enabled,
            free_trial_trading_days=settings.new_member_free_trial_trading_days,
            free_trial_auto_offer=settings.new_member_free_trial_auto_offer,
            free_trial_dm_enabled=settings.new_member_free_trial_dm_enabled,
        )
        self._system_alerts_cog = SystemAlertsCog(
            self,
            guild_id=settings.discord_guild_id,
            channel_id=_required_snowflake(channels, "system_alerts"),
            service=system_alert_service,
            check_seconds=settings.system_alert_check_seconds,
            moomoo_enabled=settings.moomoo_enabled,
            moomoo_host=settings.moomoo_host,
            moomoo_port=settings.moomoo_port,
        )
        self._payment_webhook_cog = PaymentWebhookCog(
            self,
            guild_id=settings.discord_guild_id,
            host=settings.payment_webhook_host,
            port=settings.payment_webhook_port,
            gateway=stripe_gateway,
            payment_service=membership_stripe_service,
            sync_role=self._manager_control_cog.sync_member_role,
            notify_payment=self._manager_control_cog.notify_successful_payment,
            reconciliation_minutes=settings.stripe_reconciliation_minutes,
            relay_url=(
                settings.stripe_live_webhook_relay_url
                if settings.stripe_mode.value == "live"
                else None
            ),
            relay_secret=(
                settings.stripe_live_webhook_relay_secret
                if settings.stripe_mode.value == "live"
                else ""
            ),
            relay_poll_seconds=settings.stripe_live_webhook_relay_poll_seconds,
        )
        self._card_testing_cog = CardTestingCog(
            self,
            guild_id=settings.discord_guild_id,
            owner_user_id=settings.discord_owner_user_id,
            channel_id=_required_snowflake(channels, "card_testing"),
        )
        self._gex_explorer_cog = (
            GexExplorerCog(
                self,
                service=gex_explorer_service,
                guild_id=settings.discord_guild_id,
                owner_user_id=settings.discord_owner_user_id,
                card_testing_channel_id=_required_snowflake(channels, "card_testing"),
                member_lounge_channel_id=_required_snowflake(channels, "member_chat"),
                member_role_id=_required_snowflake(roles, "member"),
                manager_role_id=_required_snowflake(roles, "manager"),
                mode=settings.gex_explorer_mode,
            )
            if (
                settings.standalone_research_tools_enabled
                and gex_explorer_service is not None
                and settings.discord_owner_user_id is not None
            )
            else None
        )
        self._stock_analyst_cog = (
            StockAnalystCog(
                self,
                service=stock_analyst_service,
                guild_id=settings.discord_guild_id,
                owner_user_id=settings.discord_owner_user_id,
                card_testing_channel_id=_required_snowflake(channels, "card_testing"),
                member_lounge_channel_id=_required_snowflake(channels, "member_chat"),
                member_role_id=_required_snowflake(roles, "member"),
                manager_role_id=_required_snowflake(roles, "manager"),
                mode=settings.stock_analyst_mode,
            )
            if (
                settings.standalone_research_tools_enabled
                and stock_analyst_service is not None
                and settings.discord_owner_user_id is not None
            )
            else None
        )
        self._research_cog = (
            ResearchCog(
                self,
                service=research_service,
                guild_id=settings.discord_guild_id,
                owner_user_id=settings.discord_owner_user_id,
                card_testing_channel_id=_required_snowflake(channels, "card_testing"),
                member_lounge_channel_id=_required_snowflake(channels, "member_chat"),
                member_role_id=_required_snowflake(roles, "member"),
                manager_role_id=_required_snowflake(roles, "manager"),
                mode=settings.research_mode,
                private_research_channel_id=(
                    _required_snowflake(channels, "flow_radar") if self._flow_cog else None
                ),
            )
            if research_service is not None and settings.discord_owner_user_id is not None
            else None
        )
        self._analysis_cog = (
            AnalysisPipelineCog(
                self,
                guild_id=settings.discord_guild_id,
                input_channel_id=_required_snowflake(channels, "analysis_input"),
                review_channel_id=_required_snowflake(channels, "analysis_review"),
                manager_role_id=_required_snowflake(roles, "manager"),
                owner_user_id=settings.discord_owner_user_id,
                input_service=signal_input_service,
                service=analysis_service,
            )
            if analysis_service is not None
            else None
        )
        self._daily_summary_cog = (
            DailySummaryCog(
                self,
                service=daily_summary_service,
                guild_id=settings.discord_guild_id,
                schedule_hhmm=settings.daily_summary_time_et,
                tracking_service=short_term_tracking_service,
                publish_legacy_results=not settings.results_review_enabled,
            )
            if daily_summary_service is not None
            else None
        )
        self._daily_results_review_cog = (
            DailyResultsReviewCog(
                self,
                service=daily_results_review_service,
                guild_id=settings.discord_guild_id,
                manager_role_id=_required_snowflake(roles, "manager"),
                owner_user_id=settings.discord_owner_user_id,
                draft_delay_minutes=settings.results_review_draft_delay_minutes,
            )
            if daily_results_review_service is not None
            else None
        )
        self._short_term_tracking_cog = ShortTermTrackingCog(
            self,
            service=short_term_tracking_service,
            guild_id=settings.discord_guild_id,
            poll_seconds=short_term_tracking_service.policy.poll_seconds,
        )
        self._swing_tracking_cog = SwingTrackingCog(
            self,
            service=swing_tracking_service,
            guild_id=settings.discord_guild_id,
            poll_seconds=swing_tracking_service.policy.poll_seconds,
        )
        self._personal_execution_cog = (
            PersonalExecutionCog(
                self,
                discord_ids=discord_ids,
                service=personal_execution_service,
                guild_id=settings.discord_guild_id,
                channel_id=_required_snowflake(channels, "moomoo_trading"),
                owner_user_id=settings.discord_owner_user_id,
                reconcile_seconds=settings.personal_reconcile_seconds,
            )
            if personal_execution_service is not None and settings.discord_owner_user_id is not None
            else None
        )
        self._moomoo_activity_cog = (
            MoomooActivityCog(
                self,
                service=moomoo_activity_service,
                discord_ids=discord_ids,
                guild_id=settings.discord_guild_id,
                owner_id=settings.discord_owner_user_id,
                reconcile_seconds=settings.moomoo_activity_reconcile_seconds,
                summary_hhmm=settings.moomoo_activity_summary_time_et,
                watch=PositionWatch(
                    settings.project_root / "var" / "private" / "position_watch.json",
                    discord_ids,
                    settings.moomoo_host,
                    settings.moomoo_port,
                )
                if settings.moomoo_activity_environment.value == "REAL"
                else None,
            )
            if moomoo_activity_service is not None
            else None
        )
        self._guild_command_target = discord.Object(id=settings.discord_guild_id)
        self._guild_commands_synced = False

    async def setup_hook(self) -> None:
        if self._flow_cog is not None:
            await self.add_cog(self._flow_cog)
        if self._legacy_alerts:
            await self.add_cog(self._signal_cog)
            if self._draft_worker_cog is not None:
                await self.add_cog(self._draft_worker_cog)
            await self.add_cog(self._card_review_cog)
            await self.add_cog(self._short_term_tracking_cog)
            await self.add_cog(self._swing_tracking_cog)
        if self._personal_execution_cog is not None:
            await self.add_cog(self._personal_execution_cog)
        if self._moomoo_activity_cog is not None:
            await self.add_cog(self._moomoo_activity_cog)
        await self.add_cog(self._manager_control_cog)
        await self.add_cog(self._system_alerts_cog)
        await self.add_cog(self._newcomer_access_cog)
        await self.add_cog(self._general_control_cog)
        await self.add_cog(self._payment_webhook_cog)
        await self.add_cog(self._card_testing_cog)
        if self._gex_explorer_cog is not None:
            await self.add_cog(self._gex_explorer_cog)
        if self._stock_analyst_cog is not None:
            await self.add_cog(self._stock_analyst_cog)
        if self._research_cog is not None:
            await self.add_cog(self._research_cog)
        if self._analysis_cog is not None:
            await self.add_cog(self._analysis_cog)
        if self._legacy_alerts and self._daily_summary_cog is not None:
            await self.add_cog(self._daily_summary_cog)
        if self._legacy_alerts and self._daily_results_review_cog is not None:
            await self.add_cog(self._daily_results_review_cog)
        self.tree.copy_global_to(guild=self._guild_command_target)
        await self._sync_guild_commands()

    async def on_ready(self) -> None:
        if not self._guild_commands_synced:
            await self._sync_guild_commands()

    async def _sync_guild_commands(self) -> None:
        try:
            await self.tree.sync(guild=self._guild_command_target)
        except discord.HTTPException as exc:
            logger.warning(
                "event=guild_command_sync_failed status=%s error_type=%s",
                exc.status,
                type(exc).__name__,
            )
            return
        self._guild_commands_synced = True
