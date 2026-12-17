from datetime import UTC, datetime, timedelta

import pytest

from app.bot.flow_delivery import daily_card, option_room, trade_card
from app.services.flow import signal_data
from app.services.flow_strategy import Signal
from app.services.trading_calendar import ET

START = datetime(2026, 12, 11, 9, 51, tzinfo=ET)
END = START + timedelta(minutes=10)


def _proxy(symbol="GLD", direction="CALL"):
    stop, target = (98, 103) if direction == "CALL" else (102, 97)
    signal = Signal("trend", START, direction, 100, stop, target, 15, "区间突破")
    return {
        "symbol": symbol,
        "proxy": True,
        "signal": signal_data(signal),
        "entry_at": START.astimezone(UTC).isoformat(),
        "route_reason": "期权价差过大",
    }


@pytest.mark.parametrize(
    ("symbol", "futures", "direction", "label"),
    [
        ("SPY", "MES / ES", "CALL", "看多"),
        ("QQQ", "MNQ / NQ", "PUT", "看空"),
        ("GLD", "MGC / GC", "CALL", "看多"),
    ],
)
def test_entry_shows_only_etf_prices_and_futures_direction(symbol, futures, direction, label):
    assert option_room(symbol) == "flow_futures"
    trade = _proxy(symbol, direction)
    card = trade_card(trade)
    assert "模拟入场" in card.title and futures in card.title and label in card.title
    assert "盘中跟踪" in card.description and "09:51 入场" in card.description
    assert "最长观察 15 分钟" in card.description
    fields = {f.name: f.value for f in card.fields}
    assert fields == {
        f"{symbol} 触发": "$100.00",
        f"{symbol} 目标": "$103.00" if direction == "CALL" else "$97.00",
        f"{symbol} 失效": "$98.00" if direction == "CALL" else "$102.00",
        "未选期权原因": trade["route_reason"],
    }
    assert "仅按 ETF 点位提示期货方向" in card.footer.text
    assert "无期货行情" in card.footer.text


@pytest.mark.parametrize(
    ("reason", "label"),
    [("TP", "目标"), ("SL", "失效"), ("TIME", "时限"), ("CLOSE", "收盘"), ("GAP", "中断")],
)
def test_exit_and_replay_show_etf_outcome_and_et_times_without_fills(reason, label):
    trade = dict(_proxy(), reason=reason, exit_at=END.astimezone(UTC).isoformat())
    card = trade_card(trade, closed=True, demo=True)
    assert "模拟离场" in card.title and "MGC / GC 看多" in card.title
    assert "内部测试 · 历史回放" in card.description
    assert "09:51 入场" in card.description and "10:01 离场" in card.description
    assert label in card.description
    assert trade["route_reason"] in [field.value for field in card.fields]
    text = str(card.to_dict())
    assert text.count("$") == 3
    assert all(word not in text for word in ("盈亏", "成交", "收益", "买价", "费用"))


def test_etf_with_valid_option_keeps_the_option_card():
    trade = {
        "symbol": "GLD",
        "contract": "GLD 12/18 100C",
        "signal": signal_data(Signal("trend", START, "CALL", 100, 98, 103, 40, "区间突破")),
        "entry": 1.25,
        "entry_at": START.isoformat(),
        "exit": 1.75,
        "exit_at": END.isoformat(),
        "reason": "TP",
        "net": 48,
    }
    card = trade_card(trade, closed=True)
    assert trade["contract"] in card.title and "离场" in card.title
    assert "+40.00%" in card.description
    assert "净盈亏" not in str(card.to_dict())
    assert "MGC" not in str(card.to_dict())


def test_daily_keeps_etf_outcomes_separate_from_option_stats_and_rows():
    stamps = dict(entry_at=START.isoformat(), exit_at=END.isoformat(), entry=2.0)
    options = [
        dict(stamps, symbol="GLD", contract="GLD 12/18 100C", reason="TP", exit=2.5),
        dict(stamps, symbol="AMD", contract="AMD 12/18 100P", reason="SL", exit=1.5),
        dict(stamps, symbol="SPY", contract="SPY 12/18 100C", reason="TIME", unpriced=True),
    ]
    proxies = [
        dict(_proxy(), reason=reason, exit_at=END.isoformat())
        for reason in ("TP", "TP", "SL", "TIME", "CLOSE", "GAP")
    ]
    state = dict(
        trades=options,
        receipts={f"entry{i}": i + 10 for i in range(len(options) + len(proxies))},
        observed=389,
        expected=389,
    )
    baseline = daily_card(START.date(), state)
    card = daily_card(START.date(), {**state, "trades": options + proxies})
    assert card.title == "开盘首破 · 收盘"
    assert card.description == baseline.description
    assert "上涨比例 **50.0%** · 已计 2 笔" in card.description
    assert "上涨 1 笔 · 下跌 1 笔 · 持平 0 笔" in card.description
    assert card.to_dict()["fields"][:-1] == baseline.to_dict()["fields"]
    index, stocks, coverage, summary = card.fields
    assert index.name == "🧭 ETF 期权"
    assert "GLD 12/18 100C" in index.value and "$2.00 → $2.50 · +25.00%" in index.value
    assert "AMD 12/18 100P" in stocks.value and "$2.00 → $1.50 · -25.00%" in stocks.value
    assert "未定价 1 笔" in coverage.value
    assert "ETF 方向观察 · 6 次" in summary.name
    assert "触及目标 2 次 · 失效 1 次" in summary.value
    assert "到时或收盘 2 次 · 数据中断 1 次" in summary.value
    assert all(term not in str(card.to_dict()) for term in ("模拟", "盈亏", "费用", "胜率", "张"))


def test_proxy_only_day_does_not_report_unpriced_options_or_win_rate():
    trade = dict(_proxy(), reason="TP", exit_at=END.isoformat())
    state = dict(trades=[trade, trade], observed=389, expected=389, receipts={"entry0": 111})
    card = daily_card(START.date(), state)
    assert "上涨比例 **—** · 已计 0 笔" in card.description
    assert "未投递入场 0 笔 · 未定价 0 笔" in card.fields[0].value
    assert len(card.fields) == 2 and "触及目标 1 次" in card.fields[1].value
