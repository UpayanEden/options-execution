from decimal import Decimal


def apply_fill(held, basis, units, price):
    """Weighted average carrying price and realized gross cash for this execution."""
    new=held+units
    if held==0 or (held>0)==(units>0):
        return new,(abs(held)*basis+abs(units)*price)/abs(new),Decimal(0)
    closed=min(abs(held),abs(units))
    realized=closed*(price-basis)*(1 if held>0 else -1)
    new_basis=Decimal(0) if new==0 else (basis if (new>0)==(held>0) else price)
    return new,new_basis,realized
