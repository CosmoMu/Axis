"""Evaluate the frozen five-minute rule using only price bars available at each tick."""

from collections import Counter
from datetime import date

from app.services.spy_direction import forecast
from scripts.spy_close_replay import sessions


def evaluate(days):
    counts = Counter()
    for rows in days.values():
        for n in range(5, len(rows) - 4, 5):
            counts["slots"] += 1
            row = rows[n - 1]
            outlook = forecast(rows[:n], row.ts, rows[-1].ts)
            if not outlook:
                if n >= 15:
                    raise ValueError(f"Unexpectedly skipped {row.ts}")
                continue
            counts[outlook.bias] += 1
            if outlook.bias == "中性":
                continue
            future = rows[n + 4]
            if outlook.until != future.ts:
                raise ValueError("Wrong target timestamp")
            move = future.close - row.close
            counts["calls"] += 1
            counts["flat"] += move == 0
            counts["always_up"] += move > 0
            counts["always_down"] += move < 0
            if move * (1 if outlook.bias == "偏多" else -1) > 0:
                counts["hits"] += 1
                counts[outlook.bias + "命中"] += 1
    return counts


if __name__ == "__main__":
    data = sessions()
    for name, days in (
        ("development", {d: bars for d, bars in data.items() if d <= date(2026, 9, 23)}),
        ("holdout", {d: bars for d, bars in data.items() if d > date(2026, 9, 23)}),
    ):
        c = evaluate(days)
        print(name, min(days), max(days), len(days), dict(c))
        print(
            f"Coverage {c['calls'] / c['slots']:.2%}, "
            f"directional hit rate {c['hits'] / c['calls']:.2%}"
        )
