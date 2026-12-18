"""Compare simultaneous SPY predictions against a settled, unadjusted daily close."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from math import isfinite
from statistics import fmean

from app.services.flow_strategy import _close
from app.services.spy_close_models import MODELS, VERSION
from app.services.trading_calendar import ET

CHECKS = (120, 60, 30, 15)
WINDOW = 20
MIN_DAYS = 5


def _price(value) -> bool:
    return type(value) in (float, int) and isfinite(value) and value > 0


def score(day: date, actual: float, history: dict, models=MODELS) -> dict:
    """One vote per day. Model comparison requires identical, on-time predictions."""
    end = _close(day)
    if not end or not _price(actual):
        raise ValueError("A trading day and a positive close are required")
    opened = end.replace(hour=9, minute=30)
    expected = int((end - opened).total_seconds() // 300) - 1
    comparisons = {key: [] for key in models}
    points = {}
    shown = {}
    for key, row in sorted(history.items()):
        try:
            at = datetime.fromisoformat(row["asof"])
            sent = datetime.fromisoformat(row.get("delivered") or row["updated"])
        except (ValueError, KeyError, TypeError):
            continue
        if not at.tzinfo or not sent.tzinfo:
            continue
        at = at.astimezone(ET)
        if not (opened < at <= sent < end and sent - at < timedelta(seconds=90)):
            continue
        stamp = at.strftime("%H:%M")
        if _price(row.get("center")):
            shown[stamp] = {"center": row["center"], "error": round(row["center"] - actual, 4)}
        if key != stamp or at.second or at.microsecond or at.minute % 5:
            continue
        centers = row.get("centers", {})
        if row.get("version") != VERSION or not all(_price(centers.get(m)) for m in models):
            continue
        for model in models:
            comparisons[model].append(abs(centers[model] - actual))
        remaining = int((end - at).total_seconds() // 60)
        if remaining in CHECKS:
            points[str(remaining)] = {m: round(abs(centers[m] - actual), 6) for m in models}
    count = len(comparisons[models[0]])
    scores = {}
    if count:
        for model, errors in comparisons.items():
            mae = fmean(errors)
            late = fmean(row[model] for row in points.values()) if points else None
            scores[model] = {
                "mae": round(mae, 6),
                "focus_mae": round(late, 6) if late is not None else None,
                "score": round((mae + late) / 2, 6) if late is not None else None,
            }
    return dict(
        day=str(day),
        version=VERSION,
        actual=actual,
        observations=count,
        expected=expected,
        eligible=count >= 0.60 * expected and len(points) >= 3,
        models=scores,
        checkpoints=points,
        published=shown,
    )


def ranking(reports: list[dict], before: date, *, models=MODELS, window=WINDOW) -> dict:
    """No label from the decision day, no model-specific choice of sessions."""
    eligible = {
        r["day"]: r
        for r in reports
        if r.get("eligible")
        and r.get("version") == VERSION
        and r["day"] < str(before)
        and all(m in r["models"] for m in models)
    }
    days = sorted(eligible)[-window:]
    table = {}
    if days:
        for m in models:
            table[m] = {
                metric: round(fmean(eligible[d]["models"][m][metric] for d in days), 6)
                for metric in ("mae", "focus_mae", "score")
            }
    best = min(table, key=lambda k: (table[k]["score"], table[k]["mae"])) if table else None
    return dict(days=days, metrics=table, best=best)


# The last 20 completed sessions of the frozen SPY replay through 2026-12-17.
# Used only until there is a matched, prospective option-chain sample.
INITIAL = "gap"


def choose(reports: list[dict], day: date) -> dict:
    if day <= date(2026, 12, 17):
        return {"model": "original", "source": "pre_replay", "days": 0, "through": None}
    table = ranking(reports, day)
    enough = len(table["days"]) >= MIN_DAYS
    return {
        "model": table["best"] if enough else INITIAL,
        "source": "live" if enough else "price_replay",
        "days": len(table["days"]),
        "through": table["days"][-1] if enough else "2026-12-17",
    }
