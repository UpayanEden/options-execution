"""Sizing and margin preview from the audited V1 source. Money inputs are rupees."""
from decimal import Decimal


def entry_units(stock_lots, default_lots, lot_size, spot, stock_cap, stock_used, available):
    if min(stock_lots, default_lots) < 0 or lot_size < 1 or spot <= 0:
        raise ValueError("Invalid lot or spot")
    fixed = stock_lots or default_lots
    if fixed:
        return fixed * lot_size
    budget = max(Decimal(0), min(available, stock_cap-stock_used))
    per_lot = spot * lot_size * Decimal(".125")
    return int(budget / per_lot) * lot_size


def margin_allows(initial, final, net, debits, positions, reserve_per_position, minimum_free_fraction):
    numbers = (initial, final, net, debits, reserve_per_position, minimum_free_fraction)
    if not all(n.is_finite() for n in numbers) or min(initial, final, reserve_per_position) < 0:
        return False
    free = net - max(initial, final)
    return (net > 0 and free >= positions * reserve_per_position
            and free / (net + max(Decimal(0), debits)) >= minimum_free_fraction)
