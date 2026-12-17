from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from app.bot.flow_cards import EQUITIES, market, radar, research
from app.integrations.flow_quotes import SYMBOLS
from app.services.flow_strategy import Bar
from app.services.flow_universe import session_symbols
from app.services.trading_calendar import ET

START = datetime(2026, 12, 11, 9, 31, tzinfo=ET)
PRIOR = [Bar(START + timedelta(minutes=i), 100, 101, 99, 100, 1) for i in range(20)]
NOW = START + timedelta(minutes=20)
UP = [*PRIOR, Bar(NOW, 102, 104, 102, 103, 20)]
DOWN = [*PRIOR, Bar(NOW, 98, 98, 96, 97, 20)]


@pytest.mark.parametrize("builder", [market, radar, research])
def test_replay_labels_et_and_skips_future_bars(builder):
    data = {"SPY": UP, "QQQ": DOWN, "NVDA": UP, "AMD": DOWN}
    demo = builder(data, NOW.astimezone(UTC), demo=True)
    assert "内部测试 · 历史回放" in demo.description
    assert "2026-12-11 09:51 ET" in demo.description
    assert "历史回放" not in builder(data, NOW).description
    future = replace(UP[-1], ts=NOW + timedelta(minutes=1), high=200)
    assert (
        demo.to_dict()
        == builder({**data, "SPY": [*UP, future], "NVDA": [*UP, future]}, NOW, True).to_dict()
    )


@pytest.mark.parametrize("builder", [market, radar, research])
def test_empty_stale_and_missing_bars_do_not_create_fake_prices(builder):
    for invalid in ([], PRIOR, [*UP[:5], *UP[6:]], [*UP, UP[-1]]):
        symbol = "NVDA" if builder == radar else "SPY"
        field = builder({symbol: invalid}, NOW).fields[0]
        assert field.name == symbol
        assert "不可用" in field.value
        assert "$" not in field.value


def _session(end, close=100):
    start = end.replace(hour=9, minute=31)
    rows = [
        Bar(start + timedelta(minutes=i), 100, 100.3, 99.7, 100, 1000)
        for i in range(int((end - start).total_seconds() // 60))
    ]
    return rows + [Bar(end, 100, max(close, 100) + 0.1, min(close, 100) - 0.1, close, 1700)]


def test_market_tracks_first_thirty_minutes_and_session_vwap():
    end = NOW.replace(hour=10, minute=40)
    rows = _session(end, 100.7)
    rows[29] = replace(rows[29], high=100.6)
    rows[30] = replace(rows[30], high=105)
    card = market({"SPY": rows, "QQQ": _session(end, 99.3)}, end)
    assert "市场脉搏" in card.title
    spy, qqq = card.fields
    assert "$100.70" in spy.name and "较开盘 +0.70%" in spy.name
    assert "VWAP $100.03 · 较均价 +0.66%" in spy.value
    assert "低 $99.70　高 $100.60 · 区间上方" in spy.value
    assert "QQQ" in qqq.name and "较开盘 -0.70%" in qqq.name
    assert "低 $99.70　高 $100.30 · 区间下方" in qqq.value


@pytest.mark.parametrize("builder", [market, research])
def test_retired_gold_input_cannot_add_a_panel_or_a_missing_data_warning(builder):
    card = builder({"SPY": UP, "GLD": DOWN}, NOW)
    assert card.to_dict() == builder({"SPY": UP}, NOW).to_dict()
    assert "不可用" in card.fields[1].value and card.fields[1].name == "QQQ"
    assert all(word not in str(card.to_dict()) for word in ("GLD", "黄金"))


def test_early_session_does_not_present_provisional_levels_as_a_breakout():
    data = {"SPY": UP, "NVDA": UP, "AMD": DOWN}
    card = radar(data, NOW)
    assert "个股雷达" in card.title and "还在形成" in card.description
    assert "等待首破时段" in card.fields[-1].value
    assert len(card.fields[:-1]) == len(EQUITIES) == 10
    assert "暂高 $104.00" in card.fields[0].value and "21/30" in card.fields[0].value
    assert "暂低 $96.00" in card.fields[1].value
    assert all("首次" not in field.name for field in card.fields[:-1])
    assert all("不可用" in item.value for item in card.fields[2:-1])
    assert "开盘区间形成中" in market(data, NOW).fields[0].value


@pytest.mark.parametrize("price,direction", [(100.7, "首次上破"), (99.3, "首次下破")])
def test_radar_matches_real_w1_candidate_in_both_directions(price, direction):
    end = NOW.replace(hour=10, minute=40)
    data = {s: _session(end, price) for s in SYMBOLS}
    card = radar(data, end)
    assert "OpenD 真实行情" in card.footer.text and "非入场信号" in card.description
    assert "W1" not in card.description and "首破" not in card.description
    assert card.fields[-1].name == "判断规则"
    assert "W1" in card.fields[-1].value and "65 分起" in card.fields[-1].value
    assert "10:01–11:30 / 13:30–15:20 ET · 观察中" in card.fields[-1].value
    assert tuple(field.name.split(" · ")[0] for field in card.fields[:-1]) == EQUITIES
    assert all(f"{direction} · 匹配 80/100" in field.name for field in card.fields[:-1])
    assert all("10:40 首破" in field.value for field in card.fields[:-1])
    assert len(card) < 6000 and "OpenD" not in radar(data, end, True).description


def test_failed_first_close_consumes_only_its_side_but_wicks_and_ties_do_not():
    end = NOW.replace(hour=10, minute=40)
    bars = _session(end, 100.7)
    bars[30] = replace(bars[30], high=101, low=99, close=100.3)
    bars[-1] = replace(bars[-1], high=101.4, low=99.8)
    field = radar({"NVDA": bars}, end).fields[0]
    assert "首次上破 · 匹配 60/100 · 未达标" in field.name
    assert "10:40 首破" in field.value and "下沿 $99.70（未破）" in field.value
    later = end + timedelta(minutes=5)
    bars.extend(_session(later, 102)[-5:])
    repeat = radar({"NVDA": bars}, later).fields[0]
    assert "匹配" not in repeat.name and "首次" not in repeat.name
    assert repeat.value.splitlines()[-1] == field.value.splitlines()[-1]
    later += timedelta(minutes=5)
    bars.extend(_session(later, 99.3)[-5:])
    other = radar({"NVDA": bars}, later).fields[0]
    assert "首次下破" in other.name
    assert "10:40 首破" in other.value and "10:50 首破" in other.value


def test_out_of_window_first_break_does_not_reset_at_afternoon_open_or_short_session():
    noon = NOW.replace(hour=12, minute=0)
    bars = _session(noon, 100.7)
    paused = radar({"NVDA": bars}, noon)
    assert "午间暂停" in paused.fields[-1].value and "时段外" in paused.fields[0].name
    later = noon + timedelta(minutes=90)
    bars.extend(_session(later, 101.5)[-90:])
    resumed = radar({"NVDA": bars}, later)
    assert "观察中" in resumed.fields[-1].value and "12:00 首破" in resumed.fields[0].value
    assert "匹配" not in resumed.fields[0].name
    short = radar({}, noon.replace(month=11, day=27))
    assert "13:30" not in short.fields[-1].value and "今日观察结束" in short.fields[-1].value


def test_research_uses_distinct_rolling_open_prices_and_never_invents_longer_history():
    end = NOW.replace(hour=10, minute=30)
    bars = _session(end, 102)
    bars[-5] = replace(bars[-5], open=103, high=103)
    bars[-15] = replace(bars[-15], open=101, high=101)
    card = research({"SPY": bars}, end)
    assert "多周期研究" in card.title
    assert market({"SPY": bars}, end).fields[0].value.endswith(card.fields[0].value)
    assert market({"SPY": UP}, NOW).fields[0].value.endswith("5 分 +3.00%　15 分 +3.00%　60 分 —")
    assert card.fields[0].value == "5 分 -0.97%　15 分 +0.99%　60 分 +2.00%"
    assert "会员交流" in card.fields[-1].value and "/research ticker:SPY" in card.fields[-1].value
    assert research({"SPY": UP}, NOW).fields[0].value == "5 分 +3.00%　15 分 +3.00%　60 分 —"
    empty = {"SPY": [replace(PRIOR[0], volume=0)]}
    assert "VWAP 不可用" in market(empty, START).fields[0].value
    assert research(empty, START).fields[0].value.count("—") == 3


@pytest.mark.parametrize(
    "hour,minute,phase",
    [
        (10, 0, "等待首破时段"),
        (10, 1, "观察中"),
        (11, 30, "观察中"),
        (11, 31, "午间暂停"),
        (13, 29, "午间暂停"),
        (13, 30, "观察中"),
        (15, 20, "观察中"),
        (15, 21, "今日观察结束"),
    ],
)
def test_radar_et_minute_boundaries(hour, minute, phase):
    stamp = NOW.replace(hour=hour, minute=minute, second=12).astimezone(UTC)
    assert phase in radar({}, stamp).fields[-1].value


def test_radar_groups_current_prices_and_separates_opening_range_from_watch():
    end = NOW.replace(hour=10, minute=40)
    data = {"NVDA": _session(end, 101), "AMD": _session(end, 99), "TSLA": _session(end, 100.3)}
    card = radar(data, end)
    assert "高于区间　**NVDA**" in card.description
    assert "低于区间　**AMD**" in card.description
    assert "区间内　**TSLA**" in card.description
    assert "缺少行情　AAPL、MSFT" in card.description
    assert "个股观察" in card.fields[-1].value
    assert "暂无完整行情" in radar({}, end).description
    # A price returning inside the range belongs to the inside group even after an earlier break.
    data["AMD"].append(Bar(end + timedelta(minutes=1), 99, 100.1, 98.9, 100, 1000))
    back = radar(data, end + timedelta(minutes=1))
    assert "区间内　**AMD**" in back.description and "10:40 首破" in back.fields[1].value


@pytest.mark.parametrize(
    ("n", "bounds"),
    [
        (4, "开盘 5 分钟形成中"),
        (5, "开盘 5 分钟　↑ $105.00　↓ $99.70"),
        (14, "开盘 5 分钟　↑ $105.00　↓ $99.70"),
        (15, "开盘 15 分钟　↑ $105.00　↓ $94.00"),
        (29, "开盘 15 分钟　↑ $105.00　↓ $94.00"),
        (30, "滚动 20 分钟　↑ $100.30　↓ $99.70"),
    ],
)
def test_stock_next_minute_boundaries_match_watch_reference(n, bounds):
    bars = _session(START + timedelta(minutes=35))
    bars[2] = replace(bars[2], high=105)
    bars[7] = replace(bars[7], low=94)
    at = START + timedelta(minutes=n - 1)
    card = radar(dict.fromkeys(SYMBOLS, bars), at)
    assert bounds in card.fields[0].value
    assert not any(symbol in str(card.to_dict()) for symbol in ("SPY", "QQQ", "GLD"))


def test_early_close_and_last_watch_update():
    cut = START.replace(month=11, day=27, hour=12, minute=54)
    data = {"AAPL": _session(cut)}
    assert "滚动 20 分钟" in radar(data, cut - timedelta(minutes=1)).fields[3].value
    assert "今日个股观察已结束" in radar(data, cut).fields[3].value


def test_radar_shows_all_ranked_stocks_in_order_without_overflow():
    ranked = tuple(f"HOT{letter}" for letter in "ABCDEFGHIJKLMNO")
    end = NOW.replace(hour=10, minute=40)
    bars = dict.fromkeys((*EQUITIES, *ranked, "GLD", "SPY", "QQQ"), _session(end, 100.7))
    bars["HOTO"] = PRIOR  # Never reuse a stale quote as the latest minute.
    with session_symbols(ranked):
        card = radar(bars, end)
    assert "固定 10 只 · 热门 15 只" in card.description
    assert "缺少行情　HOTO" in card.description
    assert not any(s in str(card.to_dict()) for s in ("SPY", "QQQ", "GLD"))
    assert len(card.fields) == 14 and len(card) < 6000
    assert all(len(f.value) <= 1024 for f in card.fields)
    assert tuple(f.name.split(" · ")[0] for f in card.fields[:10]) == EQUITIES
    extra = [line for f in card.fields[10:-1] for line in f.value.splitlines()]
    assert [line.split("**")[1] for line in extra] == list(ranked)
    assert extra[0] == "**HOTA** $100.70　↑ $100.80　↓ $99.70"
    assert extra[-1] == "**HOTO**　等待分钟行情"
    assert card.fields[-1].name == "判断规则"
    assert "HOTA" not in str(radar(bars, end).to_dict())
