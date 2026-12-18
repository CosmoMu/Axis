"""Daily, restartable settlement of saved SPY forecasts. No broker writes."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta

from sqlalchemy import select

from app.db.models import FlowSession
from app.db.session import Database
from app.integrations.spy_close_actual import actual_closes
from app.services.flow_strategy import _close
from app.services.spy_close_score import choose, ranking, score
from app.services.trading_calendar import ET


async def _boards(db: Database, guild: int, day: date) -> dict:
    async with db.session() as s:
        data = await s.execute(
            select(FlowSession.session_date, FlowSession.payload["spy_close"]).where(
                FlowSession.guild_id == guild,
                FlowSession.session_date.between(day - timedelta(days=89), day),
            )
        )
        return {d: b for d, b in data if b and b.get("history")}


async def decision(db: Database, guild: int, day: date) -> dict:
    boards = await _boards(db, guild, day)
    return choose([b["review"] for d, b in boards.items() if d < day and b.get("review")], day)


async def _merge(db: Database, guild: int, day: date, **values):
    async with db.session() as s:
        row = await s.get(FlowSession, (guild, day), with_for_update=True)
        if not row or not row.payload.get("spy_close"):
            return
        row.payload = {**row.payload, "spy_close": {**row.payload["spy_close"], **values}}
        await s.commit()


async def reconcile(
    db: Database, guild: int, host: str, port: int, now: datetime
) -> tuple[bool, dict | None]:
    """Scan only the most recent 90 calendar days. Do not fetch completed labels twice."""
    day = now.astimezone(ET).date()
    boards = await _boards(db, guild, day)
    pending = [
        d
        for d, b in boards.items()
        if not b.get("review") and (end := _close(d)) and now >= end + timedelta(minutes=5)
    ]
    missing = False
    if pending:
        async with asyncio.timeout(25):
            prices = await actual_closes(host, port, min(pending), max(pending), now)
        for d in sorted(pending):
            if d not in prices:
                missing = True
                continue
            report = score(d, prices[d], boards[d]["history"])
            report.update(source="US.SPY/K_DAY/RTH/NONE", settled_at=now.isoformat())
            boards[d]["review"] = report
            await _merge(db, guild, d, review=report)
        # Keep a forward-only audit of the model choices, even on partial days.
        reports = [b["review"] for b in boards.values() if b.get("review")]
        if reports:
            last = max(d for d, b in boards.items() if b.get("review"))
            tomorrow = last + timedelta(days=1)
            await _merge(
                db,
                guild,
                last,
                ranking=ranking(reports, tomorrow),
                following=choose(reports, tomorrow),
            )
    today = boards.get(day, {})
    return missing, today.get("review") if not today.get("review_posted") else None


async def mark_posted(db: Database, guild: int, day: date):
    await _merge(db, guild, day, review_posted=True)
