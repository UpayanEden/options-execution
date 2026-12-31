"""Price a reviewed, incomplete four-leg entry. This calculation has no execution authority."""
from datetime import time
from zoneinfo import ZoneInfo

from .market_guard import validate_quote
from ..broker.kite import number
from ...strategies.iron_condor.policy import entry_strikes


class RetryMarketCondition(ValueError):
    """A safe-to-display price or size condition from the verified market feed."""


def reviewed_entry_prices(snapshot, steps, fills, settings, now, *, units, credit_floor, cutoff=time(14,40), fixed_strikes=False):
    """Return limits for three unsent legs and the gross cash if all fill at those limits."""
    local = now.astimezone(ZoneInfo("Asia/Kolkata"))
    if not retry_window(now, local.date(), cutoff) or not settings.pinned or settings.pinned <= local.date():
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
    raw, configured_floor = _selection(snapshot, contracts, settings, units, fixed_strikes)
    gross = -sum(number(f["price"])*f["units"] for f in fills)
    floor = max(number(credit_floor), configured_floor)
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
        raise RetryMarketCondition(f"Projected gross cash {gross:,.2f} is below the credit floor of {floor:,.2f}")
    return remaining,gross


def retry_window(now, session_day, cutoff=time(14,40)):
    local = now.astimezone(ZoneInfo("Asia/Kolkata"))
    return cutoff in (time(14,40), time(15,15)) and local.date() == session_day and time(9,30) <= local.time() < cutoff


def retry_prices(snapshot, steps, fills, settings, now, *, contracts, units, credit_floor, session_day, cutoff=time(14,40), fixed_strikes=False):
    if not retry_window(now, session_day, cutoff):
        raise ValueError("Outside the approved retry window")
    if [s["spec"]["contract"]["key"] for s in steps] != contracts:
        raise ValueError("Approved contracts changed")
    if any(s.get("broker_id") is not None for s in steps[1:]):
        raise ValueError("A remaining leg has a broker acknowledgement")
    rest, gross = reviewed_entry_prices(snapshot, steps, fills, settings, now,
                                        units=units, credit_floor=credit_floor, cutoff=cutoff, fixed_strikes=fixed_strikes)
    for spec in rest:
        c = spec["contract"]
        quotes = snapshot["symbols"][c["underlying"]]["contracts"]
        quote = next(q for q in quotes if q["key"] == c["key"])
        size = quote["ask_size" if spec["units"] > 0 else "bid_size"]
        if type(size) is not int or size < 0:
            raise ValueError("Invalid displayed size")
        if size < abs(spec["units"]):
            raise RetryMarketCondition(f"{c['key']} displayed size is {size} of {abs(spec['units'])} units at the limit")
    return rest, gross


def _selection(snapshot, contracts, settings, units, fixed_strikes):
    symbol = contracts[0]["underlying"]
    expiry = settings.pinned.isoformat()
    raw = snapshot["symbols"][symbol]
    grid = raw["strike_universe"][expiry]
    puts, calls = [number(k) for k in grid["PE"]], [number(k) for k in grid["CE"]]
    saved = tuple(number(contracts[i]["strike"]) for i in (2,0,3,1))
    if saved[0] <= saved[1] or saved[3] <= saved[2] or (fixed_strikes is True and saved[0] >= saved[2]):
        raise ValueError("Invalid condor strike ordering")
    if fixed_strikes is True:
        if (any(c["expiry"] != expiry or c["underlying"] != symbol for c in contracts)
                or [c["kind"] for c in contracts] != ["PE","CE","PE","CE"]
                or not all(k in puts for k in saved[:2]) or not all(k in calls for k in saved[2:])):
            raise ValueError("Approved strikes must still be listed for the saved underlying and expiry")
    elif saved != entry_strikes(number(raw["spot"]), settings, puts, calls):
        raise ValueError("The strategy no longer selects the approved strikes")
    return raw, units*(saved[0]-saved[1])*settings.minimum_credit_width


def remaining_limits(snapshot, steps, fills, settings, now, terms, *, sending_seq=None):
    """Reprice only a contiguous READY suffix using every confirmed fill in the prefix."""
    if not retry_window(now, terms["session_day"], terms["cutoff"]):
        raise ValueError("Approved window ended")
    contracts = [s["spec"]["contract"] for s in steps]
    if ([c["key"] for c in contracts] != terms["contracts"] or len(contracts) != 4
            or [s["seq"] for s in steps] != [0, 1, 2, 3]
            or [s["spec"]["units"] for s in steps] != [terms["units"]] * 2 + [-terms["units"]] * 2):
        raise ValueError("Approved basket changed")
    n = sum(s["state"] == "FILLED" for s in steps)
    expected = ["FILLED"] * n + ["READY"] * (4-n)
    if sending_seq is not None:
        if sending_seq != n or not 1 <= n <= 3:
            raise ValueError("Unexpected order in flight")
        expected[n] = "SENDING"
    if not 1 <= n <= 3 or [s["state"] for s in steps] != expected:
        raise ValueError("Outstanding order requires reconciliation")
    if any(s["broker_id"] is not None for s in steps[n:]) or any(not s["broker_id"] for s in steps[:n]):
        raise ValueError("Unexpected broker acknowledgement")
    totals = {s["tag"]: 0 for s in steps[:n]}
    books = {s["tag"]: s for s in steps[:n]}
    gross = 0
    for f in fills:
        s = books.get(f["tag"])
        if (s is None or f["broker_id"] != s["broker_id"] or f["contract"] != s["spec"]["contract"]["key"]
                or type(f["units"]) is not int or f["units"] * s["spec"]["units"] <= 0 or number(f["price"]) <= 0):
            raise ValueError("Unexpected fill evidence")
        totals[f["tag"]] += f["units"]
        gross -= number(f["price"]) * f["units"]
    if any(totals[s["tag"]] != s["spec"]["units"] for s in steps[:n]):
        raise ValueError("Incomplete confirmed quantity")
    raw, policy_floor = _selection(snapshot, contracts, settings, terms["units"], terms.get("fixed_strikes_by") is not None)
    limits = []
    for step in steps[n:]:
        spec = step["spec"]
        c = spec["contract"]
        quotes = [q for q in raw["contracts"] if q["key"] == c["key"]]
        if len(quotes) != 1:
            raise ValueError("Unique quote required")
        q = quotes[0]
        side = "ask" if spec["units"] > 0 else "bid"
        size = q[side+"_size"]
        price = number(q[side])
        if type(size) is not int or size < abs(spec["units"]) or price % number(c["tick"]):
            raise ValueError("Quoted size or tick is unavailable")
        updated = dict(spec, limit=str(price))
        validate_quote(snapshot, updated, "enter", now)
        limits.append(updated)
        gross -= price * spec["units"]
    if gross < max(terms["credit_floor"], policy_floor):
        raise ValueError("Credit floor not met")
    return limits
