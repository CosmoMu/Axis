from app.bot.flow_report import backtest_card
from app.services.flow_strategy import LABELS, STRATEGIES


def sample():
    row = dict(trades=40, win_rate=55.0, net=10.25, max_drawdown=150.23, profit_factor=1.02)
    return {
        "start": "2026-09-01",
        "end": "2026-12-11",
        "split": "2026-11-04",
        "sessions": 72,
        "complete_by_symbol": {"QQQ": 72, "SPY": 72},
        "winner": "trend",
        "strategies": {k: {"test": row, "train": row, "all": row} for k in STRATEGIES},
    }


def test_report_distinguishes_options_from_underlying_and_discloses_costs():
    report = sample()
    report["stress_net"] = -60.26
    report["options"] = dict(
        start="2026-11-30",
        end="2026-12-11",
        trades=8,
        candidates=12,
        wins=3,
        gross=6.5,
        net=-23.25,
        stress=-37.0,
    )
    card = backtest_card(report)
    assert len(card) < 6000
    assert all(not f.inline and len(f.value) <= 1024 for f in card.fields)
    assert all(label in card.fields[0].value for label in LABELS.values())
    assert "样本外" in card.fields[0].name
    assert "训练期" in card.fields[1].value
    assert "全样本" in card.fields[1].value
    assert "-$60.26" in card.fields[1].value
    assert "由盈转亏" in card.fields[1].value
    assert "1 基点" in card.fields[2].value
    assert "期权" in card.fields[-1].name
    text = card.fields[-1].value
    for detail in ("8/12", "37.50%", "+$6.50", "-$23.25", "-$37.00", "选择偏差", "1%"):
        assert detail in text
    assert "非实盘" in card.footer.text


def test_report_missing_data_is_not_a_measured_zero():
    report = sample()
    card = backtest_card(report)
    assert len(card.fields) == 3
    assert "2 基点" not in card.fields[1].value
    report["options"] = dict(start="2026-11-30", end="2026-12-11", trades=0, candidates=6, wins=0)
    text = backtest_card(report).fields[-1].value
    assert "无法计算" in text
    assert "%" not in text and "$" not in text
