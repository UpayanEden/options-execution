"""Pure decisions based on the V1 server image identified in docs/phase-0-v1-server.md."""
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from zoneinfo import ZoneInfo

from engine_v2.core.market_data.depth import levels_at_best, sweep
from engine_v2.core.orders.plan import Instrument, Leg
from engine_v2.strategies.base import Decision

D = Decimal
IST = ZoneInfo("Asia/Kolkata")


@dataclass(frozen=True)
class Settings:
    put_distance: Decimal = D(5)
    call_distance: Decimal = D(5)
    wing_pct: Decimal = D(2)
    wing_points: Decimal | None = None
    minimum_credit_width: Decimal = D(".4")
    shift_pct: Decimal = D(1)
    min_dte: int = 5
    max_dte: int = 50
    expiry_type: str = "monthly"
    pinned: date | None = None

    def __post_init__(self):
        fractions = (self.put_distance, self.call_distance, self.shift_pct, self.wing_pct)
        if any(not x.is_finite() or not 0 <= x <= 100 for x in fractions):
            raise ValueError("Percentage outside valid range")
        if not self.minimum_credit_width.is_finite() or not 0 <= self.minimum_credit_width <= 1:
            raise ValueError("Invalid credit fraction")
        if self.wing_points is not None and (not self.wing_points.is_finite() or self.wing_points <= 0):
            raise ValueError("Invalid fixed width")
        if self.expiry_type not in {"weekly", "monthly"} or not 0 <= self.min_dte <= self.max_dte:
            raise ValueError("Invalid expiry selection")


@dataclass(frozen=True)
class Quote:
    contract: Instrument
    bid: Decimal
    ask: Decimal
    bid_size: int
    ask_size: int
    at: datetime

    bids: tuple | None = None
    asks: tuple | None = None

    def close_depth(self, buy):
        return (levels_at_best(self.asks, self.ask, self.ask_size, buy=True) if buy
                else levels_at_best(self.bids, self.bid, self.bid_size, buy=False))

    def usable(self, now):
        return (0 <= (now - self.at).total_seconds() <= 10
                and self.ask.is_finite() and self.bid.is_finite()
                and 0 < self.bid <= self.ask and min(self.bid_size, self.ask_size) >= 1)

    def entry_limit(self, buy):
        tick = self.contract.tick
        price = self.ask if buy else self.bid
        if self.ask - self.bid > 3 * tick:
            price += -tick if buy else tick
        return (price / tick).quantize(D(1)) * tick


@dataclass(frozen=True)
class Position:
    state: str
    expiry: date
    units: int
    short_put: str
    long_put: str
    short_call: str
    long_call: str
    running_cash: Decimal  # Total signed premium received across all fills, before fees.
    opening_cash: Decimal | None  # Verified net premium for the entire opening condor.
    flat_side: str | None = None
    reopen_at: datetime | None = None


@dataclass(frozen=True)
class Context:
    symbol: str
    at: datetime
    spot: Decimal
    spot_at: datetime
    quotes: dict[str, Quote]
    settings: Settings
    # Positive only after verified inventory, margin, ban, cooldown and tick/quote guards.
    eligible: bool
    units: int
    trading_day: bool
    pre_expiry: date | None
    position: Position | None = None
    blocked_sides: tuple[str, ...] = ()
    strike_universe: dict | None = None


def choose_expiry(today, dates, lower, upper, kind, pinned):
    listed = sorted(set(dates))
    if pinned is not None:
        return pinned if pinned > today and pinned in listed else None
    monthly = {(d.year, d.month): d for d in listed}
    for d in listed:
        if lower <= (d - today).days <= upper:
            if (kind == "monthly" and monthly[d.year, d.month] == d
                    or kind == "weekly" and d.weekday() in (1, 2, 3)):
                return d
    return None


def entry_strikes(spot, settings, puts, calls):
    """Preserve V1 float target arithmetic at strike boundaries and fixed-point hedge lookup."""
    result = []
    for kind, distance, strikes in (("PE", settings.put_distance, puts), ("CE", settings.call_distance, calls)):
        if not strikes:
            return None
        chain = sorted(float(k) for k in strikes)
        direction = -1 if kind == "PE" else 1
        target = float(spot) * (1 + direction * float(distance) / 100)
        def snap(value):
            i = bisect_right(chain, value) - 1 if kind == "PE" else bisect_left(chain, value)
            return D(str(chain[max(0, min(i, len(chain)-1))]))
        short = snap(target)
        if settings.wing_points is None:
            long = snap(target + direction * float(spot) * float(settings.wing_pct) / 100)
        else:
            long = short + direction * settings.wing_points
            if long not in strikes:
                return None
        result.extend((short, long))
    return tuple(result)


class Condor:
    meta = {"name": "Iron Condor", "version": "original-premium-exits.2", "instrument_types": ("CE", "PE")}
    settings_schema = {
        "put_distance": ("decimal", "5", 0, 100, "Short put distance as a percentage of spot"),
        "call_distance": ("decimal", "5", 0, 100, "Short call distance as a percentage of spot"),
        "wing_pct": ("decimal", "2", 0, 100, "Wing width as a percentage of spot"),
        "wing_points": ("optional_decimal", None, 0, None, "Exact listed wing width in rupees"),
        "minimum_credit_width": ("decimal", ".4", 0, 1, "Minimum net premium divided by put width"),
        "shift_pct": ("decimal", "1", 0, 100, "Threatened short strike distance as a percentage of spot"),
        "min_dte": ("integer", 5, 0, None, "First permitted calendar day to expiry"),
        "max_dte": ("integer", 50, 0, None, "Last permitted calendar day to expiry"),
        "expiry_type": ("choice", "monthly", ("monthly", "weekly"), None, "Listed expiry frequency"),
        "pinned": ("optional_date", None, None, None, "A specific future listed expiry"),
    }

    def data_requirements(self):
        return ("spot", "option chain", "bid and ask with sizes", "exchange sessions", "verified account guards")

    def evaluate(self, ctx):
        now = ctx.at.astimezone(IST)
        if (not ctx.trading_day or not ctx.spot.is_finite() or ctx.spot <= 0
                or not 0 <= (ctx.at - ctx.spot_at).total_seconds() <= 10):
            return ()
        p, settings = ctx.position, ctx.settings
        if p and p.state not in {"OPEN", "SIDE_FLAT"}:
            return ()
        quotes = [q for q in ctx.quotes.values() if q.contract.underlying == ctx.symbol]
        if p:
            expiry = p.expiry
            if now.date() > expiry:
                return ()
            close = self._price_close(ctx, p)
            if close is None:
                return ()
            debit, near_short, legs = close
            profit = p.running_cash - debit
            if profit >= p.opening_cash / 2:
                return (Decision("exit", legs, "Gross profit at executable depth reached 50% of the original net premium."),)
            if near_short and profit >= p.opening_cash / 4:
                return (Decision("exit", legs, "Gross profit reached 25% of the original net premium and spot is within 3% of a held short strike or has breached it."),)
            if now.time() >= time(15,20):
                return ()
        else:
            if not time(9,30) <= now.time() < time(14,40):
                return ()
            listed = ([date.fromisoformat(d) for d in ctx.strike_universe] if ctx.strike_universe is not None
                      else [date.fromisoformat(q.contract.expiry) for q in quotes])
            expiry = choose_expiry(now.date(), listed, settings.min_dte, settings.max_dte, settings.expiry_type, settings.pinned)
        if not ctx.eligible or expiry is None:
            return ()
        chain = {(q.contract.kind, q.contract.strike): q for q in quotes if q.contract.expiry == expiry.isoformat()}
        if ctx.strike_universe is None:
            puts=[k for typ,k in chain if typ=="PE"]
            calls=[k for typ,k in chain if typ=="CE"]
        else:
            listed=ctx.strike_universe.get(expiry.isoformat(),{})
            puts=[D(str(k)) for k in listed.get("PE",())]
            calls=[D(str(k)) for k in listed.get("CE",())]
        strikes = entry_strikes(ctx.spot, settings, puts, calls)
        if strikes is None:
            return ()
        selected=list(zip(("PE","PE","CE","CE"),strikes))
        if not all(k in chain for k in selected):
            return ()
        sp, lp, sc, lc = (chain[k] for k in selected)
        if p:
            decision = self._shift(ctx, p, (sp,lp), (sc,lc))
            return (decision,) if decision else ()
        if ctx.units <= 0 or not all(q.usable(ctx.at) for q in (sp,lp,sc,lc)):
            return ()
        legs = tuple(Leg(q.contract, sign*ctx.units, q.entry_limit(sign>0))
                     for q,sign in ((lp,1),(lc,1),(sp,-1),(sc,-1)))
        credit = legs[2].limit + legs[3].limit - legs[0].limit - legs[1].limit
        width = sp.contract.strike - lp.contract.strike
        if width > 0 and credit < width * settings.minimum_credit_width:
            return ()
        return (Decision("enter", legs, "Selected expiry, strikes and executable entry limits meet the premium threshold."),)

    def _price_close(self, ctx, p):
        if (p.opening_cash is None or not p.opening_cash.is_finite() or p.opening_cash <= 0
                or not p.running_cash.is_finite() or p.units <= 0):
            return None
        buys, sells = [], []
        debit = D(0)
        near_short = False
        for side, short, long in (("PUT", p.short_put, p.long_put), ("CALL", p.short_call, p.long_call)):
            if side == p.flat_side:
                continue
            for key, buy in ((short, True), (long, False)):
                q = ctx.quotes.get(key)
                if not q or not q.usable(ctx.at):
                    return None
                contract = q.contract
                if (contract.key != key or contract.underlying != ctx.symbol or contract.expiry != p.expiry.isoformat()
                        or contract.kind != ("PE" if side == "PUT" else "CE")):
                    return None
                fills = sweep(q.close_depth(buy), p.units)
                if sum(size for _, size in fills) != p.units:
                    return None
                cash = sum(price * size for price, size in fills)
                limit = fills[-1][0]
                if buy:
                    debit += cash
                    buys.append(Leg(contract, p.units, limit))
                    near_short |= (contract.strike >= ctx.spot * D(".97") if side == "PUT"
                                   else contract.strike <= ctx.spot * D("1.03"))
                else:
                    debit -= cash
                    sells.append(Leg(contract, -p.units, limit))
        return debit, near_short, tuple(buys + sells)

    def _shift(self, ctx, p, put, call):
        for side,short,long,new,direction in (("PUT",p.short_put,p.long_put,put,-1),("CALL",p.short_call,p.long_call,call,1)):
            if side in ctx.blocked_sides or side == p.flat_side:
                continue
            a, b = ctx.quotes.get(short), ctx.quotes.get(long)
            if not a:
                continue
            threshold = float(ctx.spot)*(1+direction*float(ctx.settings.shift_pct)/100)
            if direction*(float(a.contract.strike)-threshold)>0:
                continue
            if not b or not all(q.usable(ctx.at) for q in (a,b,*new)):
                return None
            new_short, new_long = new
            legs = (Leg(a.contract,p.units,a.ask), Leg(new_long.contract,p.units,new_long.ask),
                    Leg(b.contract,-p.units,b.bid), Leg(new_short.contract,-p.units,new_short.bid))
            return Decision("adjust",legs,f"The current {side.lower()} short reached the configured shift distance.")
        if p.flat_side and p.flat_side not in ctx.blocked_sides and p.reopen_at and ctx.at >= p.reopen_at:
            a,b = put if p.flat_side == "PUT" else call
            if a.usable(ctx.at) and b.usable(ctx.at):
                return Decision("adjust",(Leg(b.contract,p.units,b.ask),Leg(a.contract,-p.units,a.bid)),
                                "The saved flat-side reopen time has arrived.")
        return None
