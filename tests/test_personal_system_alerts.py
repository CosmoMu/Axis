from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.bot.cogs.system_alerts import alert_embed
from app.db.models import GuildConfig, SystemAlert
from app.db.session import Database
from app.services.system_alerts import AlertDecision, SystemAlertService, SystemAlertSnapshot

EXECUTION = "Moomoo Personal Execution"
MIRROR = "Moomoo Real Account Mirror"
START = datetime(2026, 9, 1, 17, 0, tzinfo=UTC)


def _card(service, error, detail, *, recovered=False):
    snapshot = SystemAlertSnapshot(
        id=uuid4(),
        severity="WARNING",
        service=service,
        error_type=error,
        affected="private context should not be rendered",
        detail=detail,
        first_seen=START,
        last_seen=START,
        occurrence_count=4,
        resolved_at=START + timedelta(seconds=3723) if recovered else None,
    )
    return alert_embed(AlertDecision("RECOVERY" if recovered else "ALERT", snapshot))


@pytest.mark.parametrize("recovered", [True, False])
@pytest.mark.parametrize(
    "service,error,detail,affected,reason",
    [
        (
            EXECUTION,
            "MOOMOO_PERSONAL_RECONCILIATION_FAILED",
            "MOOMOO_TRADE_CONNECTION_FAILED",
            "个人交易对账",
            "无法连接券商交易网关",
        ),
        (
            EXECUTION,
            "PERSONAL_EXECUTION_PUBLICATION_FAILED",
            "BROKER_ACK_INVALID",
            "个人信号跟随",
            "委托状态待核实",
        ),
        (
            MIRROR,
            "MOOMOO_ACTIVITY_MIRROR_FAILED",
            "MOOMOO_FILL_LIST_FAILED",
            "真实账户成交与持仓同步",
            "无法读取成交记录",
        ),
        (
            MIRROR,
            "MOOMOO_ACTIVITY_SUMMARY_FAILED",
            "TimeoutError",
            "真实账户收盘汇总",
            "请求超时",
        ),
    ],
)
def test_personal_fault_and_recovery_render_only_localized_text(
    service, error, detail, affected, reason, recovered
):
    embed = _card(service, error, detail, recovered=recovered)
    fields = {item.name: item.value for item in embed.fields}
    assert fields["服务"] == ("个人交易执行" if service == EXECUTION else "真实账户记录")
    assert fields["状态"] == ("已恢复" if recovered else "警告")
    assert affected in fields["影响范围"]
    assert reason in fields["此前原因" if recovered else "原因"]
    assert fields["开始时间（美东）"] == "09/01 13:00"
    assert embed.footer.text == "AXIS 系统 · 累计发生 4 次"
    if recovered:
        assert fields["恢复时间（美东）"] == "09/01 14:02"
        assert fields["持续时间"] == "1小时2分3秒"
    else:
        assert "持续时间" not in fields
    rendered = str(embed.to_dict())
    assert all(field not in rendered for field in (service, error, detail, "private context"))


@pytest.mark.parametrize("service", [EXECUTION, MIRROR])
@pytest.mark.parametrize("recovered", [False, True])
@pytest.mark.parametrize("detail", [None, "UNKNOWN_CODE", "MOOMOO_FILL_LIST_FAILED @everyone"])
def test_unknown_causes_use_generic_chinese_message(service, recovered, detail):
    card = _card(service, "FUTURE_INTERNAL_ERROR", detail, recovered=recovered)
    rendered = str(card.to_dict())
    assert "具体原因尚未确认。" in rendered
    assert "FUTURE_INTERNAL_ERROR" not in rendered and "private context" not in rendered
    if detail:
        assert detail not in rendered


@pytest.mark.parametrize("recovered", [False, True])
def test_other_moomoo_services_keep_existing_rendering(recovered):
    embed = _card("Moomoo OpenD / Quote", "MOOMOO_OPEND_UNAVAILABLE", "test", recovered=recovered)
    fields = {field.name: field.value for field in embed.fields}
    assert fields["Service"] == "Moomoo OpenD / Quote"
    assert fields["Status"] == ("RECOVERY" if recovered else "WARNING")
    if recovered:
        assert fields["Downtime"] == "1h 2m 3s"
    else:
        assert fields["Error"] == "MOOMOO_OPEND_UNAVAILABLE"
        assert fields["Detail"] == "test"


@pytest.mark.asyncio
async def test_original_open_alert_is_recovered_once_without_changing_fingerprint():
    db = Database("sqlite+aiosqlite:///:memory:")
    key = dict(
        service=EXECUTION,
        error_type="MOOMOO_PERSONAL_RECONCILIATION_FAILED",
        affected="Owner-only personal execution",
    )
    try:
        async with db.engine.begin() as connection:
            await connection.run_sync(GuildConfig.__table__.create)
            await connection.run_sync(SystemAlert.__table__.create)
        async with db.session() as session:
            session.add(GuildConfig(guild_id=1))
            await session.commit()
        service = SystemAlertService(db)
        first = await service.report_failure(1, severity="ERROR", detail="TimeoutError", **key)
        await service.mark_notified(first.alert.id)
        assert alert_embed(first).title == "🚨 AXIS 系统告警"
        assert (await service.report_failure(1, severity="ERROR", **key)).action == "SUPPRESSED"
        result = await service.report_recovery(1, **key)
        assert result is not None and result.action == "RECOVERY"
        assert result.alert.id == first.alert.id
        assert alert_embed(result).title == "✅ AXIS 服务已恢复"
        assert await service.report_recovery(1, **key) is None
        async with db.session() as session:
            stored = await session.get(SystemAlert, first.alert.id)
            assert stored.fingerprint == service.fingerprint(**key)
            assert stored.detail == "TimeoutError"
            assert stored.occurrence_count == 2
            assert stored.resolved_at is not None
    finally:
        await db.dispose()
