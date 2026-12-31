"""Price a reviewed, incomplete four-leg entry. This calculation has no execution authority."""
from datetime import time
from zoneinfo import ZoneInfo

from .market_guard import validate_quote
from ..broker.kite import number
from ...strategies.iron_condor.policy import entry_strikes


def reviewed_entry_prices(snapshot, steps, fills, settings, now, *, units, credit_floor):
    """Return limits for three unsent legs and the gross cash if all fill at those limits."""
    local = now.astimezone(ZoneInfo("Asia/Kolkata"))
    if not time(9,30) <= local.time() < time(14,40) or not settings.pinned or settings.pinned <= local.date():
        raise ValueError("Outside the entry window")
    if type(units) is not int or units <= 0 or number(credit_floor) <= 0:
        raise ValueError("Invalid approved quantity or credit floor")
    if ([row["seq"] for row in steps] != [0,1,2,3] or
            [row["state"] for row in steps] != ["FILLED","NOT_SENT","NOT_SENT","NOT_SENT"]):
        raise ValueError("The reviewed fill or one of the unsent legs changed")
    specs = [row["spec"] for row in steps]
    contracts = [step["contract"] for step in specs]
    symbol = contracts[0]["underlying"]
    expiry = settings.pinned.isoformat()
    if (len({c["key"] for c in contracts}) != 4 or [c["kind"] for c in contracts] != ["PE","CE","PE","CE"]
            or any(c["underlying"] != symbol or c["expiry"] != expiry for c in contracts)
            or [step["units"] for step in specs] != [units,units,-units,-units]):
        raise ValueError("Contract identity, quantity or expiry changed")
    if not fills or any(f["tag"] != steps[0]["tag"] or f["contract"] != contracts[0]["key"]
                        or type(f["units"]) is not int or f["units"] <= 0 or number(f["price"]) <= 0 for f in fills
                        ) or sum(f["units"] for f in fills) != units:
        raise ValueError("Opening hedge fills do not match the approved quantity")
    raw = snapshot["symbols"][symbol]
    grid = raw["strike_universe"][expiry]
    expected = entry_strikes(number(raw["spot"]),settings,[number(k) for k in grid["PE"]],[number(k) for k in grid["CE"]])
    saved = tuple(number(contracts[i]["strike"]) for i in (2,0,3,1))
    if saved != expected or saved[0] <= saved[1] or saved[3] <= saved[2]:
        raise ValueError("The strategy no longer selects the approved strikes")
    gross = -sum(number(f["price"])*f["units"] for f in fills)
    floor = max(number(credit_floor), units*(saved[0]-saved[1])*settings.minimum_credit_width)
    remaining = []
    for step in specs[1:]:
        c = step["contract"]
        rows = [q for q in raw["contracts"] if q["key"] == c["key"]]
        if len(rows) != 1:
            raise ValueError("A remaining leg lacks a unique quote")
        quote = rows[0]
        price = number(quote["ask"] if step["units"] > 0 else quote["bid"])
        candidate = dict(step,limit=str(price))
        validate_quote(snapshot,candidate,"enter",now)
        if price % number(c["tick"]):
            raise ValueError("Price falls outside the tick grid")
        gross -= price*step["units"]
        remaining.append(candidate)
    if gross < floor:
        raise ValueError("Projected cash at all three limits misses the gross credit floor")
    return remaining,gross
