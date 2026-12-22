"""Compare quote ledgers without publishing or mutating either plan."""

from copy import deepcopy
from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from app.bot.cogs.flow import FlowCog
from app.services.flow import EQUITY_RULE
from app.services.trading_calendar import ET
from scripts import flow_strategy_watch as watch
from tests.test_flow_etf_review import _trade
from tests.test_flow_etf_routing import CLOSE, bars, snapshot

DAY = date(2026, 12, 14)
OPENING = "个股 / 入场 / 开盘首破"
NO_ADD = "个股 / 退出 / 不加仓"


def day_state(day):
    def trade(i, price, **kwargs):
        row = _trade(price, symbol="NVDA", **kwargs)
        row["entry_at"] = f"{day}T1{i}:00:02-05:00"
        row["exit_at"] = f"{day}T1{i}:10:02-05:00"
        return row

    common = dict(finished=True, expected=389, observed=389)
    return dict(
        **common,
        etf_watch={"equity_since": f"{day}T09:31:00-05:00", "review": {"auto_switch": False}},
        trades=[trade(i, 2, etf_shadow=True) for i in range(2)],
        trend=dict(
            **common,
            delivery="channels",
            receipts={"entry0": 44, "entry1": 45},
            trades=[
                trade(i, 1.55, entry_rule=EQUITY_RULE, comparisons={"no_add": trade(i, 1.65)})
                for i in range(2)
            ],
        ),
    )


def sessions(n=5):
    return [(d, day_state(d)) for d in (DAY + timedelta(days=i) for i in range(n))]


def test_separate_controls_net_costs_and_sample_floor():
    rows = sessions()
    before = deepcopy(rows)
    assert not watch.compare(rows[:-1])["leads"]
    result = watch.compare(rows)
    assert rows == before and result["auto_switch"] is False
    assert set(result["leads"]) == {OPENING, NO_ADD}
    summary = result["leads"][OPENING]
    assert summary["front"]["net_usd"] == 73.9
    assert summary["control"]["net_usd"] == 973.9
    assert summary["control"]["max_drawdown_usd"] == 0
    assert summary["control"]["net_win_pct"] == 100


@pytest.mark.parametrize("case", ["late", "gap", "no_receipt", "shared", "unpriced", "drawdown"])
def test_bad_coverage_or_higher_drawdown_does_not_trigger(case):
    rows = sessions()
    row = rows[-1][1]
    if case == "late":
        row["etf_watch"]["equity_since"] = f"{rows[-1][0]}T13:30:00-05:00"
    elif case == "gap":
        row["observed"] -= 1
    elif case == "no_receipt":
        row["trend"]["receipts"]["entry0"] = "deleted"
    elif case == "shared":
        row["trend"]["receipts"]["entry0"] = 45
    elif case == "unpriced":
        row["trades"][0]["unpriced"] = True
    elif case == "drawdown":
        row["trades"][0]["exit"] = 1.20
    assert OPENING not in watch.compare(rows)["leads"]


def test_lotto_has_separate_one_contract_result():
    rows = sessions(1)
    item = _trade(2)
    item.update(shadow=True, bid=2, quote_at=item.pop("exit_at"))
    item["plan"].update(qty=1, remaining=1)
    rows[0][1]["spy_lotto"] = item
    result = watch.compare(rows)
    assert result["lotto"]["net_usd"] == 47.99
    assert result["comparisons"][OPENING]["front"]["samples"] == 2


def test_warning_v2_restarts_comparison_window_without_hindsight():
    rows = sessions(6)
    day, current = rows[-1]
    current["etf_watch"]["warning_since"] = current["etf_watch"]["equity_since"]
    for trade in current["trend"]["trades"]:
        trade["entry_timing"] = "warning_v2"
    result = watch.compare(rows, features={})
    assert result["entry_timing"] == "warning_v2" and result["sessions"] == [str(day)]
    assert not result["leads"] and not result["auto_switch"]
    assert all("入场过滤" not in k for k in result["comparisons"])
    current["trend"]["trades"][0].pop("entry_timing")
    assert not watch.compare(rows)["sessions"]
    current["trend"]["trades"][0]["entry_timing"] = "warning_v2"
    current["etf_watch"]["warning_since"] = f"{day}T10:15:00-05:00"
    assert not watch.compare(rows)["sessions"]


@pytest.mark.asyncio
async def test_comparison_notifies_only_on_transition(monkeypatch):
    rows = sessions()

    class Settings:
        discord_guild_id = watch.GUILD_ID

        def require_database_url(self):
            return None

    monkeypatch.setattr(watch.Settings, "load", lambda _: Settings())
    monkeypatch.setattr(watch, "Database", lambda _: AsyncMock())
    monkeypatch.setattr(watch, "read_sessions", AsyncMock(return_value=rows))

    def at(d):
        return datetime(d.year, d.month, d.day, 16, 30, tzinfo=ET)

    result = await watch.run(None, at(rows[-1][0]))
    assert set(result["new_leads"]) == {OPENING, NO_ADD}
    next_day = DAY + timedelta(days=7)
    rows.append((next_day, day_state(next_day)))
    result = await watch.run(None, at(next_day))
    assert result["leads"] and not result["new_leads"]
    assert (await watch.run(None, at(next_day).replace(hour=10)))["status"] == "no_close"


@pytest.mark.asyncio
async def test_production_never_switches_to_w1_on_disabled_trend():
    source = AsyncMock()
    cog = FlowCog(None, None, {}, source, multi_only=True, trend_enabled=False)
    state = {}
    await cog._advance_plans(state, {"NVDA": bars(70)}, snapshot(70).timestamp, CLOSE)
    assert not state["trades"] and not state.get("retests")
    source.quotes.assert_not_awaited()
    source.expirations.assert_not_awaited()
