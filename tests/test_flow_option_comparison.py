"""Pairwise quote ledger accounting, delivery isolation and a read-only CLI."""

from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from json import dumps, loads
from unittest.mock import Mock

import pytest
from sqlalchemy import event

from app.db.models import FlowSession, GuildConfig
from app.db.session import Database
from app.integrations.flow_quotes import OptionQuote
from app.services.flow_plan import CONTROLS, PRIMARY, premium_targets, start_plan, step_plan
from app.services.trading_calendar import ET
from scripts import flow_option_comparison as report

DAY = date(2026, 12, 15)
OPEN = datetime(2026, 12, 15, 10, 11, tzinfo=ET)


def stamp(minute):
    return (OPEN + timedelta(minutes=minute)).isoformat()


def plan(policy, qty=3, initial=1):
    return dict(
        policy=policy,
        initial_ask=initial,
        qty=qty,
        remaining=qty,
        spent=qty * initial * 100,
        events=[],
        exit_qty=0,
    )


def trade(primary=1.20, other=0.90):
    return {
        "entry_at": stamp(0),
        "entry": 1.0,
        "code": "US.NVDA261221P120000",
        "symbol": "NVDA",
        "plan": plan("risk20"),
        "exit_at": stamp(9),
        "exit": primary,
        "comparisons": {"base20": dict(plan=plan("base20"), exit_at=stamp(7), exit=other)},
    }


def book(*trades, start=500):
    return {
        "trades": list(trades),
        "receipts": {f"entry{i}": start + i for i in range(len(trades))},
    }


def test_add_two_reductions_and_stop_consumes_only_remaining_contracts():
    t = trade(primary=1.30)
    t["plan"].update(
        added_qty=2,
        spent=520,
        remaining=0,
        exit_qty=2,
        events=[
            dict(action="ADD", qty=2, price=1.10, remaining=5, at=stamp(1)),
            dict(action="TP1", qty=2, price=1.25, remaining=3, at=stamp(2)),
            dict(action="TP2", qty=1, price=1.50, remaining=2, at=stamp(3)),
        ],
    )
    result = report.summarize([(DAY, book(t))])
    # 520 total cost and 660 in reductions plus exit, across five whole contracts.
    assert "正式 · 胜率 100.00% · 毛额 +140.00 · 加压后 +118.20" in result
    assert "对照 · 胜率 0.00% · 毛额 -30.00 · 加压后 -41.70" in result
    assert "对照减正式 -170.00" in result
    # Five buy/sell events of 3, 2, 2, 1 and 2 contracts. The one-lot minimum applies once.
    assert "估算佣金 6.85 · 扣佣后 +133.15 · 扣佣胜率 100.00%" in result
    assert "估算佣金 3.90 · 扣佣后 -33.90 · 扣佣胜率 0.00%" in result
    assert "扣佣后差额 -167.05" in result


def test_tp1_without_reduction_and_flat_bid_are_not_a_win():
    t = trade()
    t.update(entry=4, exit=4, plan=plan("risk20", 1, 4))
    t["plan"]["events"] = [dict(action="TP1", qty=0, price=5, remaining=1, at=stamp(1))]
    t["comparisons"]["base20"].update(plan=plan("base20", 1, 4), exit=4)
    result = report.summarize([(DAY, book(t))])
    assert result.count("胜率 0.00% · 毛额 +0.00 · 加压后 -10.00") == 2
    # A zero-quantity TP never incurs commission.
    assert result.count("估算佣金 2.00 · 扣佣后 -2.00 · 扣佣胜率 0.00%") == 2


def test_net_win_rate_is_trade_based_and_excludes_zero_net():
    # $3 gross with $3.90 commission, then a one-lot $2 win with exactly $2 commission.
    flat = trade()
    flat.update(entry=4, exit=4.02, plan=plan("risk20", 1, 4))
    flat["comparisons"]["base20"].update(plan=plan("base20", 1, 4), exit=4.02)
    result = report.summarize([(DAY, book(trade(1.01), flat, trade(1.10)))])
    assert "正式 · 胜率 100.00% · 毛额 +35.00" in result
    assert "估算佣金 9.80 · 扣佣后 +25.20 · 扣佣胜率 33.33%" in result
    assert "不含第三方费用" in result


def test_expected_missing_variants_follow_the_original_primary_policy():
    old, new = trade(), trade()
    new["plan"]["policy"] = "risk30"
    result = report.summarize([(DAY, book(old, new))])
    old_group, new_group = result.split("正式方案 · 受限加仓＋提前移动 30%")
    assert "受限加仓＋提前移动＋两根确认 20%" not in old_group
    assert "受限加仓＋提前移动 30%" not in old_group
    assert old_group.count(" · 配对 ") == 8
    assert "受限加仓＋提前移动 20% · 配对 0 · 跟踪中 0 · 缺数据 1" in new_group
    assert "受限加仓＋提前移动＋两根确认 20% · 配对 0 · 跟踪中 0 · 缺数据 1" in new_group
    assert "受限加仓＋提前移动 30%" not in new_group
    assert new_group.count(" · 配对 ") == 10


def test_new_control_has_no_missing_penalty_for_an_earlier_risk20_entry():
    old, new = trade(), trade()
    new["comparisons"]["risk30"] = dict(plan=plan("risk30"), exit=1.40, exit_at=stamp(5))
    result = report.summarize([(DAY, book(old, new))])
    assert "受限加仓＋提前移动 30% · 配对 1 · 跟踪中 0 · 缺数据 0" in result
    assert "受限加仓＋提前移动＋两根确认 20% · 配对 0 · 跟踪中 0 · 缺数据 1" in result


def test_dynamic_holds_compare_fixed_risk30_separately_and_keep_last_runner():
    legacy = trade()
    legacy["plan"]["policy"] = "risk30"
    live = trade()
    live.update(
        hold_rule="dynamic_v1",
        entry=2,
        plan=plan("risk30", 2, 2),
        exit_at=stamp(60),
        exit=3,
        comparisons={"risk30": dict(plan=plan("risk30", 2, 2), exit_at=stamp(15), exit=2.20)},
    )
    live["plan"].update(
        remaining=1,
        events=[
            dict(action="TP1", qty=1, remaining=1, at=stamp(22), price=2.40),
            dict(action="TP2", qty=0, remaining=1, at=stamp(37), price=2.80),
        ],
    )
    pending = deepcopy(live)
    del pending["exit_at"], pending["exit"]
    missing = deepcopy(live)
    del missing["comparisons"]["risk30"]
    result = report.summarize([(DAY, book(legacy, live, pending, missing))])
    old, dynamic = result.split("正式方案 · 动态续持 · 15 分钟复核")
    assert "1 个入场日 · 1 笔" in old and old.count(" · 配对 ") == 10
    assert "原方案最长 15 分钟" not in old
    assert "1 个入场日 · 3 笔" in dynamic and dynamic.count(" · 配对 ") == 11
    assert "原方案最长 15 分钟 · 配对 1 · 跟踪中 1 · 缺数据 1" in dynamic
    # TP2 did not sell the runner. Charge commission for entry, TP1 and final exit only.
    assert "估算佣金 3.30 · 扣佣后 +136.70" in dynamic
    assert "对照减正式 -100.00 · 扣佣后差额 -99.30" in dynamic


def test_dedup_shared_receipt_isolate_legacy_private_and_deleted():
    t = trade()
    state = book(t, trade(), trade(), trade(), dict(trade(), proxy=True), {"entry": 9})
    state["trades"][1]["missed_entry"] = True
    state["receipts"]["entry2"] = "deleted"
    del state["receipts"]["entry3"]
    state["trend"] = dict(book(deepcopy(t)), delivery="channels")
    state["shadow"] = book(trade(500))
    first = report.summarize([(DAY, state)])
    assert "独立入场 1 · 合并重复 1 · 未投递或已删除 3" in first
    assert "正式 · 胜率 100.00% · 毛额 +60.00" in first
    state["trend"] = dict(book(trade(1.50), start=600), delivery="channels")
    assert "毛额 +210.00" in report.summarize([(DAY, state)])
    for private in ({"owner_id": 111, "delivery": "channels"}, {"delivery": "dm"}):
        view = dict(state, trend={**state["trend"], **private})
        assert "独立入场 1 · 合并重复 0" in report.summarize([(DAY, view)])


def test_different_denominators_for_open_missing_and_paid_pairs():
    t1, t2, t3, t4 = trade(), trade(0.99), trade(1.50), trade(1.60)
    for t in [t1, t2, t3, t4]:
        t["comparisons"]["no_add"] = dict(plan=plan("no_add"), exit_at=stamp(8), exit=1.10)
    t2["comparisons"]["base20"]["unpriced"] = True
    del t3["comparisons"]["base20"]
    t4["comparisons"]["base20"] = dict(plan=plan("base20"))
    t4["comparisons"]["no_add"]["exit_at"] = stamp(24 * 60)
    state = book(t1, t2, t3, t4)
    result = report.summarize([(DAY, state)])
    assert "覆盖 2026-12-15 至 2026-12-15 · 1 个入场日 · 4 笔" in result
    assert "原版 20% · 配对 1 · 跟踪中 1 · 缺数据 2" in result
    assert "不加仓 · 配对 3 · 跟踪中 0 · 缺数据 1" in result
    assert "正式 · 胜率 100.00% · 毛额 +60.00" in result
    assert "正式 · 胜率 66.67% · 毛额 +207.00" in result
    assert "对照 · 胜率 100.00% · 毛额 +90.00" in result
    state["finished"] = True
    assert "配对 1 · 跟踪中 0 · 缺数据 3" in report.summarize([(DAY, state)])


@pytest.mark.parametrize(
    "error", ["zero", "nan", "bad_time", "no_quote", "bad_qty", "bad_event", "stale"]
)
def test_fail_closed_without_making_up_values(error):
    t = trade()
    if error == "zero":
        t["exit"] = 0
    elif error == "nan":
        t["exit"] = float("nan")
    elif error == "bad_time":
        t["exit_at"] = stamp(-1)
    elif error == "no_quote":
        t["exit"] = None
    elif error == "bad_qty":
        t["plan"]["remaining"] = 2
    elif error == "bad_event":
        t["plan"]["events"] = [dict(action="ADD", qty=1, price=None, at=stamp(3))]
    elif error == "stale":
        t["plan"]["events"] = [dict(action="TP1", qty=1, price=1.25, at=stamp(12))]
    result = report.summarize([(DAY, book(t))])
    assert "配对 0 · 跟踪中 0 · 缺数据 1" in result
    assert "对照减正式 —" in result and "胜率 —" in result and "0.00" not in result


@pytest.mark.asyncio
async def test_only_target_guild_and_date_range_are_read_without_writes():
    db = Database("sqlite+aiosqlite:///:memory:")
    guild = report.GUILD_ID
    statements = []
    try:
        async with db.engine.begin() as conn:
            await conn.run_sync(GuildConfig.__table__.create)
            await conn.run_sync(FlowSession.__table__.create)
        async with db.session() as session:
            for g, offset in [(guild, -1), (guild, 0), (guild, 1), (guild, 2), (7, 0)]:
                session.add(
                    FlowSession(
                        guild_id=g,
                        session_date=DAY + timedelta(days=offset),
                        payload={"offset": offset},
                    )
                )
            await session.commit()
        event.listen(
            db.engine.sync_engine,
            "before_cursor_execute",
            lambda conn, cursor, stmt, *args: statements.append(stmt),
        )
        end = DAY + timedelta(days=1)
        assert await report.read_sessions(db, DAY, end) == [
            (DAY, {"offset": 0}),
            (end, {"offset": 1}),
        ]
        assert len(statements) == 1 and statements[0].startswith("SELECT")
    finally:
        await db.dispose()


def test_cli_uses_et_thirty_days_and_rejects_reversed_range(monkeypatch, capsys):
    async def fake(start, end):
        return f"{start} {end}"

    monkeypatch.setattr(report, "run", fake)
    assert report.main(["--to", "2026-12-15"]) == 0
    assert capsys.readouterr().out.strip() == "2026-11-16 2026-12-15"
    assert report.main(["--from", "2026-12-14", "--to", "2026-12-15"]) == 0
    assert capsys.readouterr().out.strip() == "2026-12-14 2026-12-15"
    with pytest.raises(SystemExit):
        report.main(["--from", "2026-12-15", "--to", "2026-12-14"])


def test_cli_refuses_other_guild_and_sanitizes_errors(monkeypatch, capsys):
    cfg = Mock(discord_guild_id=1)
    settings = Mock(return_value=cfg)
    monkeypatch.setattr(report.Settings, "load", settings)
    monkeypatch.setattr(report, "Database", lambda *_: pytest.fail("attempted connection"))
    assert report.main([]) == 1
    cfg.require_database_url.assert_not_called()
    settings.side_effect = RuntimeError("sensitive error text")
    assert report.main([]) == 1
    text = capsys.readouterr()
    assert "sensitive" not in text.err and "RuntimeError" in text.err and not text.out


def test_real_policy_plans_survive_json_round_trip_and_missing_variants_are_counted():
    q = OptionQuote("US.SPY261218C650000", 0.99, 1, OPEN, "SPY", date(2026, 12, 18), 650, "CALL")

    def leg(name):
        p = start_plan(q.ask, targets=premium_targets(Decimal(1000)), policy=name)
        for i, bid in enumerate((1.10, 1.25, 1.51, 1.18), start=1):
            tick = replace(q, bid=bid, ask=bid, timestamp=OPEN + timedelta(minutes=i))
            if reason := step_plan(p, tick, confirmed=True):
                break
        return dict(
            plan=p, exit=tick.bid, reason=reason or "TIME", exit_at=tick.timestamp.isoformat()
        )

    t = dict(
        entry=q.ask,
        entry_at=q.timestamp.isoformat(),
        code=q.code,
        symbol=q.symbol,
        comparisons={name: leg(name) for name in CONTROLS},
        **leg(PRIMARY),
    )
    result = report.summarize([(DAY, loads(dumps(book(t))))])
    assert result.count("配对 1 · 跟踪中 0 · 缺数据 0") == len(CONTROLS)
    assert "正式 · 胜率 100.00% · 毛额 +117.00 · 加压后 +95.43" in result
    assert "对照 · 胜率 100.00% · 毛额 +94.00 · 加压后 +81.06" in result
    assert "对照减正式 -23.00" in result
    del t["comparisons"]["trend20"]
    assert "两根确认 · 配对 0 · 跟踪中 0 · 缺数据 1" in report.summarize([(DAY, book(t))])


def test_score30_matches_base30_independently_and_counts_only_priced_decisions():
    def triggered(score, action="EXIT"):
        t = trade()
        t["comparisons"] = {
            "base30": dict(plan=plan("base30"), exit_at=stamp(3), exit=0.70),
            "score30": dict(
                plan=plan("score30"),
                exit_at=stamp(3),
                exit=0.70,
                decision=dict(at=stamp(3), score=score, action=action, reason="private note"),
            ),
        }
        return t

    add = triggered(85, "ADD")
    add["unpriced"] = True  # The two 30% controls can still be compared with each other.
    leg = add["comparisons"]["score30"]
    leg.update(exit=0.90, exit_at=stamp(5))
    leg["plan"].update(
        added_qty=3,
        remaining=6,
        spent=513,
        events=[dict(action="ADD", qty=3, price=0.71, at=stamp(3), remaining=6)],
    )
    untouched = triggered(None)
    del untouched["comparisons"]["score30"]["decision"]
    for control in untouched["comparisons"].values():
        control.update(exit=1.20)
    missing = triggered(70)
    missing["comparisons"]["base30"]["unpriced"] = True
    pending = deepcopy(add)
    del pending["comparisons"]["score30"]["exit_at"]
    del pending["comparisons"]["score30"]["exit"]
    state = book(add, triggered(0), triggered(None), untouched, missing, pending, triggered(80))
    state["receipts"]["entry6"] = "deleted"
    state["trend"] = dict(book(deepcopy(add)), delivery="channels")
    state["shadow"] = book(triggered(99))
    result = report.summarize([(DAY, state)])
    assert "共同定价 4 笔 · 配对触发 3 笔 · 已评分 2 笔 · 触发后加仓 1 笔" in result
    assert "全部配对 · 初始止损 30% · 胜率 25.00% · 毛额 -210.00" in result
    assert "全部配对 · 重新评分 · 胜率 50.00% · 毛额 -93.00" in result
    assert "仅触发配对 · 初始止损 30% · 胜率 0.00% · 毛额 -270.00" in result
    assert "仅触发配对 · 重新评分 · 胜率 33.33% · 毛额 -153.00" in result
    assert "仅触发配对 · 重评版减原版 +117.00" in result
    assert "private note" not in result
    assert "触及 -30% 重新评分 · 配对 4" in result


def test_score30_never_infers_a_trigger_from_an_ordinary_add_or_missing_decision():
    t = trade()
    for name in ("base30", "score30"):
        p = plan(name)
        p.update(
            added_qty=2,
            spent=520,
            remaining=5,
            events=[dict(action="ADD", qty=2, price=1.10, at=stamp(1), remaining=5)],
        )
        t["comparisons"][name] = dict(plan=p, exit=1.35, exit_at=stamp(4))
    result = report.summarize([(DAY, book(t))])
    assert "共同定价 1 笔 · 配对触发 0 笔 · 已评分 0 笔 · 触发后加仓 0 笔" in result
    assert "仅触发配对" not in result
    t["comparisons"]["score30"]["unpriced"] = True
    missing = report.summarize([(DAY, book(t))])
    assert "共同定价 0 笔" in missing and "全部配对" not in missing
