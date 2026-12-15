"""Constructing a bot with retired signal channels must not start legacy jobs."""

from unittest.mock import MagicMock

import pytest
from discord.ext.tasks import Loop

from app.bot.cogs.card_review import CardReviewCog
from app.bot.cogs.daily_results_review import DailyResultsReviewCog
from app.bot.cogs.daily_summary import DailySummaryCog
from app.bot.cogs.short_term_tracking import ShortTermTrackingCog
from app.bot.cogs.swing_tracking import SwingTrackingCog


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cog_cls", "extra", "loops"),
    [
        (
            DailySummaryCog,
            dict(schedule_hhmm="16:15", tracking_service=None),
            ["publish_summaries"],
        ),
        (
            DailyResultsReviewCog,
            dict(manager_role_id=2, owner_user_id=3, draft_delay_minutes=10),
            ["results_loop"],
        ),
        (ShortTermTrackingCog, dict(poll_seconds=5), ["tracking_loop"]),
        (SwingTrackingCog, dict(poll_seconds=5), ["tracking_loop"]),
        (
            CardReviewCog,
            dict(
                publication_service=None,
                tracking_service=None,
                swing_tracking_service=None,
                trade_plan_service=None,
                personal_execution_service=None,
                channel_id=5,
                manager_role_id=2,
                member_role_id=4,
                owner_user_id=3,
            ),
            ["review_queue", "publication_queue"],
        ),
    ],
)
async def test_retired_signal_jobs_wait_for_registration(monkeypatch, cog_cls, extra, loops):
    started, cancelled = [], []
    monkeypatch.setattr(Loop, "start", lambda loop: started.append(loop))
    monkeypatch.setattr(Loop, "cancel", lambda loop: cancelled.append(loop))
    cog = cog_cls(MagicMock(), service=MagicMock(), guild_id=1, **extra)
    assert not started
    await cog.cog_load()
    assert started == [getattr(cog, name) for name in loops]
    cog.cog_unload()
    assert cancelled == started
