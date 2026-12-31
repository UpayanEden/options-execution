"""Revalidate the quote for a saved live leg immediately before it can be sent."""
from datetime import datetime
from decimal import Decimal
import re
from zoneinfo import ZoneInfo

from ..broker.kite import number


class RetryQuoteChanged(ValueError):
    """A freshly approved retry price moved before a broker call."""


class EntryLimitOutsideQuote(ValueError):
    """The last local quote check rejected the saved limit before broker submission."""

    def __init__(self, limit, bid, ask):
        super().__init__(f"Leg not sent: saved limit {limit} outside current bid {bid} and ask {ask}.")


def reference_allows(snapshot, symbol, now):
    ref=snapshot.get("reference")
    if not isinstance(ref,dict) or not isinstance(ref.get("ban"),list):
        return False
    try:
        day=now.astimezone(ZoneInfo("Asia/Kolkata")).date().isoformat()
        raw=snapshot["symbols"][symbol]
        return (snapshot["trading_day"] is True and ref["day"]==day
                and datetime.fromisoformat(ref["open"])<=now<datetime.fromisoformat(ref["close"])
                and all(re.fullmatch("[0-9a-f]{64}",ref[k]) for k in ("ban_sha256","freeze_sha256"))
                and bool(re.fullmatch("[0-9a-f]{20}",ref["master"]))
                and symbol not in ref["ban"] and bool(raw.get("strike_universe")))
    except (TypeError,ValueError,KeyError):
        return False


def validate_quote(snapshot, step, operation, now):
    def fresh(stamp):
        at=datetime.fromisoformat(stamp)
        return at.tzinfo is not None and 0 <= (now-at).total_seconds() <= 10
    contract=step["contract"]
    raw=snapshot["symbols"].get(contract["underlying"])
    if (snapshot["trading_day"] is not True or not fresh(snapshot["at"]) or not raw
            or not fresh(raw["spot_at"]) or number(raw["spot"])<=0):
        raise ValueError("Live market snapshot is unavailable or stale")
    if operation!="exit" and not reference_allows(snapshot,contract["underlying"],now):
        raise ValueError("Underlying eligibility has not been verified")
    rows=[q for q in raw["contracts"] if q["key"]==contract["key"]]
    if len(rows)!=1:
        raise ValueError("No unique quote for intended contract")
    q=rows[0]
    if (not fresh(q["at"]) or any(q[k]!=contract[k] for k in ("kind","expiry","lot","freeze"))
            or any(number(q[k])!=number(contract[k]) for k in ("strike","tick"))
            or abs(step["units"])>q["freeze"] or abs(step["units"])%q["lot"]):
        raise ValueError("Contract evidence is stale or has changed")
    bid,ask=number(q["bid"]),number(q["ask"])
    if bid<=0 or ask<bid or min(q["bid_size"],q["ask_size"])<1:
        raise ValueError("Executable top of book is unavailable")
    if operation=="enter":
        mid=(bid+ask)/2
        last=number(q["last"])
        limit=number(step["limit"])
        if not bid<=limit<=ask:
            raise EntryLimitOutsideQuote(limit,bid,ask)
        if ((ask-bid)/mid>Decimal(".15")
                or abs(last-mid)>mid*Decimal(".05")
                or (step["units"]<0 and last<number(raw["spot"])*Decimal(".001"))):
            raise ValueError("Entry limit, spread or last trade fails the V1 quote guard")


def check_entry_basket(snapshot, steps, settings, now):
    """Compare the entire unsent selection and credit to the saved instance policy."""
    from datetime import time
    from engine_v2.strategies.iron_condor.policy import entry_strikes
    local=now.astimezone(ZoneInfo("Asia/Kolkata"))
    if not time(9,30)<=local.time()<time(14,40) or settings.pinned is None or settings.pinned<=local.date():
        raise ValueError("Outside the saved entry session or expiry")
    symbol=steps[0]["contract"]["underlying"]
    raw=snapshot["symbols"][symbol]
    grid=raw["strike_universe"][settings.pinned.isoformat()]
    exp=entry_strikes(number(raw["spot"]),settings,[number(x) for x in grid["PE"]],[number(x) for x in grid["CE"]])
    if exp is None:
        raise ValueError("No complete strike selection")
    roles={}
    for step in steps:
        validate_quote(snapshot,step,"enter",now)
        c=step["contract"]
        role=c["kind"],step["units"]>0
        value=(c["key"],number(c["strike"]),number(step["limit"]))
        if c["underlying"]!=symbol or c["expiry"]!=settings.pinned.isoformat() or roles.setdefault(role,value)!=value:
            raise ValueError("Conflicting option selection or price")
    order=(("PE",False),("PE",True),("CE",False),("CE",True))
    if set(roles)!=set(order) or tuple(roles[k][1] for k in order)!=exp:
        raise ValueError("Live strikes differ from the saved distances")
    sp,lp,sc,lc=(roles[k][2] for k in order)
    width=exp[0]-exp[1]
    if width<=0 or exp[3]<=exp[2] or sp+sc-lp-lc<width*settings.minimum_credit_width:
        raise ValueError("Entry width or credit differs from the saved premium requirement")
