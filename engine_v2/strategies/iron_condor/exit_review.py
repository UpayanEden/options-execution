"""Review-only original-premium thresholds, in rupees for the whole position."""
from decimal import Decimal

SIDES = {"short_put": -1, "short_call": -1, "long_put": 1, "long_call": 1}


def original_premium(entry_fills, units):
    """Reconstruct the initial credit exclusively from the four opening leg executions."""
    if type(units) is not int or units <= 0:
        return None
    received = Decimal(0)
    quantities = dict.fromkeys(SIDES, 0)
    for role, signed_units, price in entry_fills:
        if (role not in SIDES or type(signed_units) is not int or signed_units * SIDES[role] <= 0
                or not price.is_finite() or price <= 0):
            return None
        quantities[role] += signed_units
        received -= signed_units * price
    if any(quantities[role] != units * sign for role, sign in SIDES.items()):
        return None
    return received if received > 0 else None


def proposed_threshold(initial_credit, captured, distance_pct):
    """Caller supplies captured profit and strike distance under the selected accounting policy."""
    if initial_credit is None or not initial_credit.is_finite() or initial_credit <= 0:
        return None
    if captured is None or not captured.is_finite():
        return None
    if captured >= initial_credit / 2:
        return "half_credit"
    if distance_pct is not None and distance_pct.is_finite():
        if distance_pct <= 3 and captured >= initial_credit / 4:
            return "quarter_credit_near_strike"
    return None
