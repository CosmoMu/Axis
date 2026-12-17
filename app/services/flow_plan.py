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
class ExitPolicy:
    initial_loss: int = 20
    limit_add: bool = False
    early_trail: bool = False
    reversal: bool = False
    no_add: bool = False


# Version keys are persisted for the lifetime of an alert. Never reinterpret an old plan.
PRIMARY = "risk30"
POLICIES = {
    "risk20": ExitPolicy(limit_add=True, early_trail=True),
    "risk30": ExitPolicy(initial_loss=30, limit_add=True, early_trail=True),
    "confirm20": ExitPolicy(limit_add=True, early_trail=True, reversal=True),
    "base20": ExitPolicy(),
    "base25": ExitPolicy(initial_loss=25),
    "base30": ExitPolicy(initial_loss=30),
    "score30": ExitPolicy(initial_loss=30),
    "trend20": ExitPolicy(reversal=True),
    "trail20": ExitPolicy(early_trail=True),
    "combo20": ExitPolicy(reversal=True, early_trail=True),
    "no_add": ExitPolicy(no_add=True),
}
CONTROLS = tuple(k for k in POLICIES if k != PRIMARY)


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


def start_plan(ask: float, *, targets: PremiumTargets, policy: str | None = None) -> dict:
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
    rules = POLICIES[policy or "base20"]
    if rules.limit_add:
        # 10% of the combined premium cannot exceed 20% of the initial premium.
        allowance = min(allowance, spent)
    minimum_units = math.ceil(gap / (cost * _ADD_CAP)) if rules.limit_add else 1
    can_add = (
        not rules.no_add
        and gap > 0
        and allowance >= max(gap, minimum_units * cost * Decimal("1.08"))
    )
    return _new_plan(price, qty, spent, targets, policy, can_add, allowance)


def lotto_plan(ask: float) -> dict:
    """Single-contract quote reference only. No averaging or account sizing."""
    price = Decimal(str(ask))
    if not price.is_finite() or not Decimal("0.25") <= price <= 1:
        raise ValueError("Invalid SPY LOTTO premium")
    cost = price * _MULTIPLIER
    return _new_plan(price, 1, cost, PremiumTargets(cost, cost, None), PRIMARY, False, Decimal(0))


def _new_plan(price, qty, spent, targets, policy, can_add, allowance):
    rules = POLICIES[policy or "base20"]
    initial_sl = float(price * (100 - rules.initial_loss) / 100)
    return {
        **({"policy": policy, "initial_sl": initial_sl} if policy else {}),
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
        "sl": initial_sl,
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


def try_drawdown_add(plan: dict, quote: OptionQuote) -> bool:
    """Only the score30 control may trade its initial stop for a single, bounded add."""
    if (
        plan.get("policy") != "score30"
        or not plan["can_add"]
        or plan["stage"]
        or plan["added"]
        or not plan["remaining"]
        or not entry_spread_ok(quote)
        or quote.bid > plan["initial_sl"]
        or quote.ask < 0.50
    ):
        return False
    spent = Decimal(str(plan["spent"]))
    ask = Decimal(str(quote.ask))
    qty = _add_quantity(plan, quote, spent, ask)
    extra = qty * ask * _MULTIPLIER
    if not qty or extra > spent:
        return False
    units = (plan["qty"] + qty) * _MULTIPLIER
    # Retain at most another five percentage points of the original premium at risk.
    floor = (spent + extra - spent * Decimal("0.35")) / units
    if Decimal(str(quote.bid)) <= floor:
        return False
    plan.update(
        last_at=quote.timestamp.isoformat(),
        added=True,
        added_qty=qty,
        remaining=plan["remaining"] + qty,
        basis=float((spent + extra) / units),
        spent=float(spent + extra),
        sl=float(floor),
    )
    _record(plan, "ADD", qty, ask)
    return True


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


def step_plan(
    plan: dict, quote: OptionQuote, *, confirmed: bool, keep_runner: bool = False
) -> str | None:
    """Apply one matched book in time order. The caller sends any final alert."""
    if not plan["remaining"] or not 0 < quote.bid <= quote.ask < math.inf:
        return None
    if plan["last_at"] and quote.timestamp <= datetime.fromisoformat(plan["last_at"]):
        return None
    bid, ask = Decimal(str(quote.bid)), Decimal(str(quote.ask))
    sl = Decimal(str(plan["sl"]))
    plan["last_at"] = quote.timestamp.isoformat()
    if bid <= sl:
        return _close(plan, "TRAIL_SL" if plan.get("trail_sl") == plan["sl"] else "PREMIUM_SL")

    plan["peak"] = max(plan["peak"] or 0, quote.bid)
    initial = Decimal(str(plan["initial_ask"]))
    spent = Decimal(str(plan["spent"]))
    units = _MULTIPLIER * (plan["qty"] + plan.get("added_qty", int(plan["added"])))
    if POLICIES[plan.get("policy", "base20")].early_trail and (
        plan.get("trail_active") or bid * units >= spent * Decimal("1.10")
    ):
        plan["trail_active"] = True
        trail = Decimal(str(plan["peak"])) * Decimal("0.85")
        if trail > sl:
            sl = trail
            plan["sl"] = plan["trail_sl"] = float(sl)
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
    if plan["stage"] == 2:
        plan["sl"] = float(max(sl, bid * Decimal("0.85")))
        return None
    if bid * units < spent * Decimal("1.20"):
        return None

    # A gap can cross both targets. Emit just the highest action at the observed bid.
    reduce_by = plan["remaining"] // 2 if plan["stage"] == 0 else 0
    if bid * units >= spent * Decimal("1.40"):
        plan["stage"] = 2
        if plan["remaining"] - reduce_by > 1:
            reduce_by += 1
        elif not keep_runner:
            return _close(plan, "TP_FINAL")
        # In the dynamic plan TP2 can be a stop update only. Never sell the runner.
        sl = max(sl, spent * Decimal("1.20") / units, bid * Decimal("0.85"))
    elif plan["stage"] == 0:
        plan["stage"] = 1
        sl = max(sl, spent / units)
    else:
        return None
    plan.update(remaining=plan["remaining"] - reduce_by, sl=float(sl))
    if keep_runner:
        plan.update(trail_active=True, trail_sl=float(sl))
    _record(plan, f"TP{plan['stage']}", reduce_by, bid)
    return None
