"""Verify opening premium from signed executions in rupees for the whole position."""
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
