"""Offline walk-forward SPY price model audit. No reconstructed option chain."""

from __future__ import annotations

import csv
import json
from datetime import date, timedelta
from hashlib import sha256
from statistics import fmean

from app.services.flow_strategy import _close
from app.services.spy_close_models import LABELS, PRICE_WEIGHTS, VERSION, price_centers
from app.services.spy_close_score import INITIAL, WINDOW, ranking, score
from app.services.trading_calendar import TradingCalendarService
from scripts.flow_opening_replay import DATA, read_chunk

OUT = DATA / "spy_close"
KEYS = tuple(PRICE_WEIGHTS)


def sessions():
    root = DATA / "blackbox-20261212"
    chunks = []
    for name, path in (
        ("early", root / "earlier/var/flow/SPY.csv"),
        ("recent", DATA / "mtf-inputs-20261212/SPY.csv"),
    ):
        digest = json.loads((root / f"{name}.json").read_text())["hashes"]["SPY"]
        chunks.append((path, digest))
    chunks.extend(
        [
            (
                DATA.parent / "gap_video_research/replay/var/flow/SPY.csv",
                "24675c22eb85725a44af1d16777aba9f4625d4767bf000f51b87771a8fbac813",
            ),
            (
                OUT / "dec16-17.csv",
                "b81a87f0fbb2dbdb5bda341ddfb73398536aa8d699143f1b897292c42494150f",
            ),
        ]
    )
    traces = {}
    for path, digest in chunks:
        chunk = read_chunk(path, digest)
        if traces.keys() & chunk.keys():
            raise ValueError("Overlapping SPY days")
        traces.update(chunk)
    calendar = TradingCalendarService()
    for d, after in zip(list(traces)[:-1], list(traces)[1:], strict=True):
        if calendar.next_trading_day(d + timedelta(days=1)) != after:
            raise ValueError("Missing trading day")
    return traces


def write_daily(reports, walk):
    """Human-readable local audit. Blank warmup rows have no prior 20-day decision."""
    choices = {r["day"]: r["model"] for r in walk}
    metrics = ("mae", "focus_mae", "score")
    with (OUT / "daily.csv").open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.writer(file)
        writer.writerow(
            [
                "交易日",
                "实际收盘价",
                "有效时点数",
                "仅用此前20日选出的模型",
                "所选模型综合误差",
                "较现价基准减少的误差",
                *(
                    f"{LABELS[k]} · {name}"
                    for k in KEYS
                    for name in ("全天误差", "尾盘误差", "综合误差")
                ),
            ]
        )
        for r in reports:
            models = r["models"]
            key = choices.get(r["day"])
            selected = models[key]["score"] if key else None
            writer.writerow(
                [
                    r["day"],
                    r["actual"],
                    r["observations"],
                    LABELS.get(key),
                    selected,
                    round(models["spot"]["score"] - selected, 6) if key else None,
                    *(models[k][m] for k in KEYS for m in metrics),
                ]
            )


def run():
    traces = sessions()
    raw = (OUT / "actual.json").read_bytes()
    if (
        sha256(raw).hexdigest()
        != "4ae476f7052cfb065c9c198d3c7bc6d10b895808c8bbd4bf566d3ff176828817"
    ):
        raise ValueError("Unexpected SPY daily price file")
    actuals = json.loads(raw)
    reports = []
    previous = None
    for day, rows in traces.items():
        if previous:
            history = {}
            for n in range(5, len(rows), 5):
                stamp = rows[n - 1].ts
                centers, _ = price_centers(rows[:n], _close(day), previous)
                history[stamp.strftime("%H:%M")] = dict(
                    asof=stamp.isoformat(),
                    updated=stamp.isoformat(),
                    centers=centers,
                    version=VERSION,
                )
            reports.append(score(day, actuals[str(day)], history, KEYS))
        previous = rows[-1].close
    # Keep the last 60 sessions separate; the validation winner cannot
    # retroactively change the preselected model's holdout performance.
    cutoff = date.fromisoformat(reports[-60]["day"])
    end = max(traces) + timedelta(days=1)
    train = ranking(reports, cutoff, models=KEYS, window=len(reports))
    test = ranking(reports, end, models=KEYS, window=60)
    full = ranking(reports, end, models=KEYS, window=len(reports))
    recent = ranking(reports, end, models=KEYS)
    walk = []
    for i, row in enumerate(reports):
        if i < WINDOW:
            continue
        decision = ranking(reports[:i], date.fromisoformat(row["day"]), models=KEYS)
        model = decision["best"]
        walk.append(
            {
                "day": row["day"],
                "model": model,
                "selected": row["models"][model],
                "baseline": row["models"]["spot"],
            }
        )
    audit = {
        key: {k: fmean(item[key][k] for item in walk) for k in ("mae", "focus_mae", "score")}
        for key in ("selected", "baseline")
    }
    selection = recent["best"]
    if selection != INITIAL:
        raise ValueError("Review the replay result before changing the initial live model")
    results = dict(
        train=train,
        recent=recent,
        walk=walk,
        audit=audit,
        test=test,
        full=full,
        selection=selection,
        slots=sum(r["observations"] for r in reports),
        reports=reports,
    )
    write_daily(reports, walk)
    (OUT / "replay.json").write_text(json.dumps(results, indent=2))
    for part in ("train", "test", "full", "recent"):
        a = results[part]
        print(part, len(a["days"]), a["days"][0], a["days"][-1], a["best"], a["metrics"])
    print("rolling", audit)
    print("next session", selection, "slots", results["slots"])


if __name__ == "__main__":
    run()
