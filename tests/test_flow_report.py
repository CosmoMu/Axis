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


def test_html_reports_recorded_metrics_in_stable_order_without_scripts():
    from app.services.flow_portfolio import LABELS as variants
    from app.services.flow_portfolio import compare
    from app.services.flow_report import html_report

    base = dict(
        n=3,
        missing=0,
        overlaps=0,
        net=25,
        return_pct=2.50,
        fees=6.03,
        drawdown=11,
        drawdown_pct=1.09,
        marked_drawdown=15,
        marked_drawdown_pct=1.47,
    )
    dual = dict(base, n=5, overlaps=2, net=-4.25, return_pct=-0.43, drawdown=17)
    result = compare({key: base if key == "single" else dual for key in reversed(variants)})
    html = html_report("复盘 <12/15>", "观察 & 估算", [("当日", result), ("累计", result)])
    assert "复盘 &lt;12/15&gt;" in html and "观察 &amp; 估算" in html
    assert html.count("<table>") == 2 and html.count('scope="row"') == 8
    assert html.index(">单持仓<") < html.index(">双持仓<")
    for value in ("+$25.00", "-$4.25", "-$29.25", "$6.03", "+$6.00", "$15.00", "1.47%", "1.09%"):
        assert value in html
    assert 'data-label="第二笔开仓">2<' in html and ">5 / 0<" in html
    assert "研究估算" in html and "viewport" in html
    assert "<script" not in html and "http" not in html


def test_html_unpriced_is_distinct_from_measured_zero_and_escapes_text():
    from app.services.flow_report import html_report

    empty = dict(n=0, missing=2, net=0, drawdown=0, fees=0, marked_drawdown=None)
    partial = dict(n=1, missing=1, comparable=False, net=12.25, net_delta=999, drawdown=0)
    html = html_report(
        "<script>alert(0)</script>",
        "本地核验",
        [("<img src=x>", {"single": empty, "dual": partial})],
    )
    assert "<script" not in html and "<img" not in html and "&lt;img src=x&gt;" in html
    assert "有未定价记录" in html and "+$12.25" in html
    assert html.count("$0.00") == 1 and "999" not in html
    assert "分钟最大回撤" not in html and "None" not in html
    assert "暂无记录" in html_report("日内复盘", "", [("当日", {})])
