"""The independent V1 equity worker's full-depth 85 percent limit check."""
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


@dataclass(frozen=True)
class Depth:
    at: datetime
    bids: tuple
    asks: tuple


def worker_exit_limits(held, quotes, now, running_credit, spent, *, verified, eligible_session):
    """Inputs are reconciled equity leg quantities and total rupees including earlier exit fills."""
    if not held or not eligible_session or not verified or not running_credit.is_finite() or running_credit <= 0:
        return None
    limits = {}
    for key, units in held.items():
        q = quotes.get(key)
        if not units or not q or q.at.tzinfo is None or now.tzinfo is None:
            return None
        if now.astimezone(IST).date() != q.at.astimezone(IST).date() or not 0 <= (now-q.at).total_seconds() <= 120:
            return None
        remaining = abs(units)
        prices = []
        for price, size in q.asks if units < 0 else q.bids:
            if not price.is_finite() or price <= 0 or size <= 0:
                continue
            prices.append(price)
            remaining -= size
            if remaining <= 0:
                break
        if remaining > 0:
            return None
        limits[key] = max(prices) if units < 0 else min(prices)
    debit = spent - sum(qty * limits[key] for key, qty in held.items())
    return limits if debit <= running_credit * Decimal(".15") else None
