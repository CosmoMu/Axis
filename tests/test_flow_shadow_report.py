from datetime import date, timedelta
from unittest.mock import Mock

import pytest
from sqlalchemy import event

from app.db.models import FlowSession, GuildConfig
from app.db.session import Database
from app.services.flow_shadow import PLANS
from app.services.flow_weighted import ACTIVE
from scripts import flow_shadow_report as report

MONDAY = date(2026, 12, 14)
TUESDAY = MONDAY + timedelta(days=1)


def shadow(day, *trades, plans=PLANS):
    return {
        "date": day.isoformat(),
        "plans": [p.key for p in plans],
        "minutes": {"SPY": 8},
        "trades": list(trades),
    }


def trade(status, plan=ACTIVE, **values):
    return dict(plan=plan.key, status=status, **values)


def test_aggregate_each_plan_and_isolate_open_missing_and_skipped():
    monday = shadow(
        MONDAY,
        trade("closed", net=12.35, stress=10.00),
        trade("closed", net=-4.10, stress=-6.05),
        trade("missing"),
        trade("skipped"),
        trade("closed", PLANS[1], net=4.30, stress=2.30),
    )
    tuesday = shadow(
        TUESDAY,
        trade("closed", net=0, stress=-2.05),
        trade("open"),
        trade("pending"),
        plans=[ACTIVE],
    )
    header, baseline, equal, *others = report.summarize(
        [(MONDAY, monday), (TUESDAY, tuesday)]
    ).split("\n\n")
    assert "股票和 ETF 代理前向模拟" in header and "双倍滑点" in header
    assert "当前基准" in baseline and ACTIVE.label in baseline and "动量加权" in baseline
    assert "2026-12-14 至 2026-12-15 · 2 天" in baseline
    assert "已平仓 3 笔 · 盈利 1 笔 · 胜率 33.33%" in baseline
    assert "净额 +8.25 · 加压净额 +1.90" in baseline
    assert "持仓 1 · 待入场 1 · 缺失 1 · 跳过 1" in baseline
    assert "等权" in equal and "2026-12-14 至 2026-12-14 · 1 天" in equal
    assert "胜率 100.00%" in equal and "净额 +4.30 · 加压净额 +2.30" in equal
    assert len(others) == len(PLANS) - 2
    assert all("1 天" in row and "净额 —" in row and "胜率 —" in row for row in others)


def test_no_bars_or_incomplete_trades_do_not_imply_profits():
    empty = shadow(MONDAY)
    empty["minutes"] = {}
    assert report.summarize([(MONDAY, empty)]) == report.summarize([])
    pending = shadow(TUESDAY, trade("pending"))
    result = report.summarize([(TUESDAY, pending)])
    assert "待入场 1" in result and "胜率 —" in result and "0.00" not in result
    baseline = report.summarize([(MONDAY, shadow(MONDAY, trade("closed", net=0)))])
    assert "净额 +0.00 · 加压净额 —" in baseline
    with pytest.raises(ValueError, match="交易日"):
        report.summarize([(TUESDAY, empty)])


@pytest.mark.asyncio
async def test_sql_scope_is_select_only_and_excludes_option_ledger():
    db = Database("sqlite+aiosqlite:///:memory:")
    guild = report.GUILD_ID
    statements = []
    try:
        async with db.engine.begin() as conn:
            await conn.run_sync(GuildConfig.__table__.create)
            await conn.run_sync(FlowSession.__table__.create)
        async with db.session() as session:
            for guild_id, offset in [(guild, -1), (guild, 0), (guild, 1), (guild, 2), (1, 0)]:
                day = MONDAY + timedelta(days=offset)
                payload = {"shadow": shadow(day), "trades": [trade("closed", net=9000)]}
                if offset == 1:
                    del payload["shadow"]
                session.add(FlowSession(guild_id=guild_id, session_date=day, payload=payload))
            await session.commit()
        event.listen(
            db.engine.sync_engine,
            "before_cursor_execute",
            lambda conn, cursor, stmt, *args: statements.append(stmt),
        )
        assert await report.read_sessions(db, MONDAY, TUESDAY) == [(MONDAY, shadow(MONDAY))]
        assert await report.read_sessions(db, TUESDAY, TUESDAY + timedelta(days=1)) == [
            (TUESDAY + timedelta(days=1), shadow(TUESDAY + timedelta(days=1)))
        ]
        assert len(statements) == 2 and all(s.startswith("SELECT") for s in statements)
    finally:
        await db.dispose()


def test_cli_refuses_other_guild_and_sanitizes_errors(monkeypatch, capsys):
    config = Mock(discord_guild_id=1)
    settings = Mock(return_value=config)
    monkeypatch.setattr(report.Settings, "load", settings)
    monkeypatch.setattr(report, "Database", lambda *_: pytest.fail("attempted connection"))
    assert report.main([]) == 1
    config.require_database_url.assert_not_called()
    settings.side_effect = RuntimeError("sensitive error text")
    assert report.main([]) == 1
    captured = capsys.readouterr()
    assert "sensitive" not in captured.err and not captured.out
    assert "RuntimeError" in captured.err


def test_cli_et_date_defaults_and_range(monkeypatch, capsys):
    async def fake(start, end):
        return f"{start} {end}"

    monkeypatch.setattr(report, "run", fake)
    assert report.main([]) == 0
    assert capsys.readouterr().out.strip() == "2026-12-14 None"
    assert report.main(["--from", "2026-12-15", "--to", "2026-12-17"]) == 0
    assert capsys.readouterr().out.strip() == "2026-12-15 2026-12-17"
    with pytest.raises(SystemExit):
        report.main(["--to", "2026-12-10"])
