"""Executable depth ordered from the best displayed price to the worst."""


def levels_at_best(levels, best, size, *, buy):
    if levels is None:
        levels = ((best, size),)
    if not levels or levels[0] != (best, size):
        return ()
    previous = None
    for price, quantity in levels:
        if not price.is_finite() or price <= 0 or type(quantity) is not int or quantity <= 0:
            return ()
        if previous is not None and (price <= previous if buy else price >= previous):
            return ()
        previous = price
    return levels


def sweep(levels, units, *, used=0):
    """Take available units in price order after earlier fills on this observation."""
    taken = []
    for price, size in levels:
        skip = min(size, used)
        used -= skip
        take = min(units, size - skip)
        if take:
            taken.append((price, take))
            units -= take
        if not units:
            break
    return taken
