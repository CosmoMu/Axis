"""Quote-driven option guidance. Plans describe reference prices, never fills."""

from __future__ import annotations

import math
from datetime import datetime
from decimal import ROUND_CEILING, ROUND_DOWN, Decimal, InvalidOperation

from app.integrations.flow_quotes import OptionQuote, entry_spread_ok

_MULTIPLIER = 100
_ADD_CAP = Decimal("1.15")
ENTRY_MINIMUM = 500.0
_EQUITY_FRACTION = Decimal("0.20")


def premium_limit(reference_equity_usd: Decimal | None) -> float | None:
    """None means publish the equity requirement instead of guessing a balance."""
    if reference_equity_usd is None or reference_equity_usd == 0:
        return None
    if not reference_equity_usd.is_finite() or reference_equity_usd < 0:
        raise ValueError("Invalid reference equity")
    value = (reference_equity_usd * _EQUITY_FRACTION).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    return float(value)


def required_equity(spent: Decimal | float) -> int:
    """Round up to whole dollars so a displayed threshold never exceeds 20%."""
    return int((Decimal(str(spent)) / _EQUITY_FRACTION).to_integral_value(rounding=ROUND_CEILING))


def start_plan(ask: float, *, budget: float | None, minimum: float = ENTRY_MINIMUM) -> dict:
    """Size an initial alert within dollar limits, reserving one add when possible."""
    try:
        price, floor = (Decimal(str(value)) for value in (ask, minimum))
        limit = Decimal(str(budget)) if budget is not None else None
    except InvalidOperation as exc:
        raise ValueError("Invalid plan amount") from exc
    if (
        not price.is_finite()
        or not floor.is_finite()
        or floor <= 0
        or (limit is not None and (not limit.is_finite() or floor > limit))
    ):
        raise ValueError("Invalid plan limits")

    cost = price * _MULTIPLIER
    if price < Decimal("0.50") or (limit is not None and cost > limit):
        raise ValueError("Option ask outside plan range")
    reserve = cost * _ADD_CAP
    # Choose the smallest whole number of contracts meeting the requested floor.
    qty = int((floor / cost).to_integral_value(rounding=ROUND_CEILING))
    if limit is not None and qty * cost > limit:
        raise ValueError("No whole-contract size fits plan limits")

    return {
        "budget": float(limit) if limit is not None else None,
        "minimum": float(floor),
        "qty": qty,
        "remaining": qty,
        "initial_ask": float(price),
        "basis": float(price),
        "spent": float(cost * qty),
        "sl": float(price * Decimal("0.80")),
        "peak": None,
        "stage": 0,
        "can_add": limit is None or cost * qty + reserve <= limit,
        "added": False,
        "events": [],
        "last_at": None,
        "exit_qty": 0,
    }


def _record(plan: dict, action: str, qty: int, price: Decimal) -> None:
    plan["can_add"] = False
    plan["events"].append(
        {
            "action": action,
            "qty": qty,
            "remaining": plan["remaining"],
            "price": float(price),
            "basis": plan["basis"],
            "sl": plan["sl"],
            "at": plan["last_at"],
        }
    )


def _close(plan: dict, reason: str) -> str:
    plan.update(exit_qty=plan["remaining"], remaining=0, can_add=False)
    return reason


def step_plan(plan: dict, quote: OptionQuote, *, confirmed: bool) -> str | None:
    """Apply one matched book in time order. The caller sends any final alert."""
    if not plan["remaining"] or not 0 < quote.bid <= quote.ask < math.inf:
        return None
    if plan["last_at"] and quote.timestamp <= datetime.fromisoformat(plan["last_at"]):
        return None
    plan["last_at"] = quote.timestamp.isoformat()
    plan["peak"] = max(plan["peak"] or 0, quote.bid)
    bid, ask = Decimal(str(quote.bid)), Decimal(str(quote.ask))
    sl = Decimal(str(plan["sl"]))
    if bid <= sl:
        return _close(plan, "PREMIUM_SL")

    initial = Decimal(str(plan["initial_ask"]))
    spent = Decimal(str(plan["spent"]))
    new_spent = spent + ask * _MULTIPLIER
    if (
        plan["can_add"]
        and confirmed
        and initial * Decimal("1.08") <= bid < initial * _ADD_CAP
        and ask <= initial * _ADD_CAP
        and entry_spread_ok(quote)
        and (plan["budget"] is None or new_spent <= Decimal(str(plan["budget"])))
    ):
        basis = new_spent / (_MULTIPLIER * (plan["qty"] + 1))
        plan.update(
            added=True,
            remaining=plan["remaining"] + 1,
            basis=float(basis),
            spent=float(new_spent),
            sl=float(max(sl, basis * Decimal("0.90"))),
        )
        _record(plan, "ADD", 1, ask)
        return None

    # Use total premium before reductions to avoid rounding a repeating average.
    units = _MULTIPLIER * (plan["qty"] + int(plan["added"]))
    if plan["stage"] == 2:
        plan["sl"] = float(max(sl, bid * Decimal("0.85")))
        return None
    if bid * units < spent * Decimal("1.20"):
        return None

    # A gap can cross both targets. Emit just the highest action at the observed bid.
    reduce_by = plan["remaining"] // 2 if plan["stage"] == 0 else 0
    if bid * units >= spent * Decimal("1.40"):
        plan["stage"] = 2
        if plan["remaining"] - reduce_by == 1:
            return _close(plan, "TP_FINAL")
        reduce_by += 1
        sl = max(sl, spent * Decimal("1.20") / units, bid * Decimal("0.85"))
    elif plan["stage"] == 0:
        plan["stage"] = 1
        sl = max(sl, spent / units)
    else:
        return None
    plan.update(remaining=plan["remaining"] - reduce_by, sl=float(sl))
    _record(plan, f"TP{plan['stage']}", reduce_by, bid)
    return None
