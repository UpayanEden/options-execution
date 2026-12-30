"""Account gateway inputs and inventory-level option protection checks."""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID


@dataclass(frozen=True)
class Instrument:
    key: str
    underlying: str
    kind: str
    expiry: str
    strike: Decimal
    lot: int
    freeze: int
    tick: Decimal

    def validate(self):
        if not self.key or not self.underlying or self.kind not in {"EQ","CE","PE"}:
            raise ValueError("Invalid instrument")
        if type(self.lot) is not int or type(self.freeze) is not int or self.lot<1 or self.freeze<self.lot:
            raise ValueError("Invalid lot or freeze quantity")
        if not self.tick.is_finite() or self.tick<=0:
            raise ValueError("Invalid tick")
        if self.kind!="EQ":
            date.fromisoformat(self.expiry)
            if not self.strike.is_finite() or self.strike<=0:
                raise ValueError("Invalid option strike")

    def data(self):
        return dict(key=self.key,underlying=self.underlying,kind=self.kind,expiry=self.expiry,
                    strike=str(self.strike),lot=self.lot,freeze=self.freeze,tick=str(self.tick))


@dataclass(frozen=True)
class Leg:
    contract: Instrument
    units: int
    limit: Decimal

    def data(self):
        return dict(contract=self.contract.data(),units=self.units,limit=str(self.limit))


@dataclass(frozen=True)
class Group:
    id: UUID
    position: UUID


def ordered_steps(legs, symbol):
    if not legs or len(legs)>32:
        raise ValueError("Expected one to 32 legs")
    steps=[]
    for leg in sorted(legs,key=lambda x:x.units<0):  # Risk-reducing buys and protection first.
        c=leg.contract
        c.validate()
        if c.underlying!=symbol or type(leg.units) is not int or not leg.units or leg.units%c.lot:
            raise ValueError("Underlying or lot mismatch")
        if not leg.limit.is_finite() or leg.limit<=0 or leg.limit%c.tick:
            raise ValueError("Invalid limit price")
        size=c.freeze//c.lot*c.lot
        for offset in range(0,abs(leg.units),size):
            quantity=min(size,abs(leg.units)-offset)
            steps.append(Leg(c,quantity if leg.units>0 else -quantity,leg.limit).data())
    return steps


def check_protection(book):
    """Match each short against distinct units of a farther OTM hedge."""
    chains={}
    for contract,qty in book.values():
        if contract["kind"]=="EQ":
            if qty<0:
                raise ValueError("Uncovered cash short")
            continue
        chains.setdefault((contract["underlying"],contract["expiry"],contract["kind"]),[]).append(
            (Decimal(contract["strike"]),qty))
    for (_,_,kind),chain in chains.items():
        cover=0
        for _,qty in sorted(chain,reverse=kind=="CE"):
            cover+=qty
            if cover<0:
                raise ValueError("Unprotected option short")
