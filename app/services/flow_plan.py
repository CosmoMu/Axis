"""Quote-driven option guidance. Plans describe reference prices, never fills."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_CEILING, Decimal, InvalidOperation

from app.integrations.flow_quotes import OptionQuote, entry_spread_ok

_MULTIPLIER = 100
_ADD_CAP = Decimal("1.15")


@dataclass(frozen=True, slots=True)
class PremiumTargets:
    """Dollar targets at entry and after scaling in, never two independent spends."""

    entry: Decimal
    total: Decimal
    equity: Decimal | None

    @property
    def entry_limit(self) -> Decimal:
        return min(self.equity, self.total) if self.equity is not None else self.total


def premium_targets(reference_equity_usd: Decimal | None = None) -> PremiumTargets:
    value = Decimal("0") if reference_equity_usd is None else Decimal(str(reference_equity_usd))
    if not value.is_finite() or value < 0:
        raise ValueError("Invalid reference equity")
    cent = Decimal("0.01")
    return PremiumTargets(
        max(Decimal("300"), value * Decimal("0.10")).quantize(cent, rounding=ROUND_CEILING),
        max(Decimal("500"), value * Decimal("0.20")).quantize(cent, rounding=ROUND_CEILING),
        value or None,
    )


def start_plan(ask: float, *, targets: PremiumTargets) -> dict:
    """Take just enough whole contracts to meet the entry target."""
    try:
        price = Decimal(str(ask))
    except InvalidOperation as exc:
        raise ValueError("Invalid plan amount") from exc
    if not price.is_finite() or price < Decimal("0.50"):
        raise ValueError("Invalid option ask")
    if not 0 < targets.entry <= targets.total:
        raise ValueError("Invalid plan targets")

    cost = price * _MULTIPLIER
    qty = math.ceil(targets.entry / cost)
    spent = cost * qty
    if spent > targets.entry_limit:
        raise ValueError("No whole-contract size fits plan limits")

    # The last contract can overshoot the total target by less than one unit.
    # Keep only the maximum possible incremental spend, not account details.
    gap = targets.total - spent
    allowance = gap + cost * _ADD_CAP
    if targets.equity is not None:
        allowance = min(allowance, targets.equity - spent)
    can_add = gap > 0 and allowance >= max(gap, cost * Decimal("1.08"))
    return {
        "entry_target": float(targets.entry),
        "total_target": float(targets.total),
        "conditional": targets.equity is None,
        "add_limit": float(allowance) if can_add else 0.0,
        "allow_add": can_add,
        "qty": qty,
        "remaining": qty,
        "initial_ask": float(price),
        "basis": float(price),
        "spent": float(spent),
        "sl": float(price * Decimal("0.80")),
        "peak": None,
        "stage": 0,
        "can_add": can_add,
        "added": False,
        "added_qty": 0,
        "events": [],
        "last_at": None,
        "exit_qty": 0,
    }


def _add_quantity(plan: dict, quote: OptionQuote, spent: Decimal, ask: Decimal) -> int:
    unit = ask * _MULTIPLIER
    if "total_target" not in plan:
        # Older open alerts reserved a single contract under their original cap.
        budget = plan.get("budget")
        return int(budget is None or spent + unit <= Decimal(str(budget)))
    gap = Decimal(str(plan["total_target"])) - spent
    if gap <= 0:
        return 0
    qty = math.ceil(gap / unit)
    if qty * unit > Decimal(str(plan["add_limit"])):
        return 0
    if quote.ask_size is not None and quote.ask_size < qty:
        return 0
    return qty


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
    if (
        plan["can_add"]
        and confirmed
        and initial * Decimal("1.08") <= bid < initial * _ADD_CAP
        and ask <= initial * _ADD_CAP
        and entry_spread_ok(quote)
        and (added_qty := _add_quantity(plan, quote, spent, ask))
    ):
        new_spent = spent + added_qty * ask * _MULTIPLIER
        basis = new_spent / (_MULTIPLIER * (plan["qty"] + added_qty))
        plan.update(
            added=True,
            added_qty=added_qty,
            remaining=plan["remaining"] + added_qty,
            basis=float(basis),
            spent=float(new_spent),
            sl=float(max(sl, basis * Decimal("0.90"))),
        )
        _record(plan, "ADD", added_qty, ask)
        return None

    # Use total premium before reductions to avoid rounding a repeating average.
    units = _MULTIPLIER * (plan["qty"] + plan.get("added_qty", int(plan["added"])))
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
