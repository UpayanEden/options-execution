"""Durable simulated LIMIT/IOC fills at executable bid or ask, up to displayed size."""
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
import json
import sqlite3
from uuid import uuid4

from ..market_data.depth import levels_at_best, sweep


@dataclass(frozen=True)
class MarketSnapshot:
    at: datetime
    levels: dict
    available: Decimal
    # Provider's peak margin requirement for the complete proposed action, in rupees.
    required: Decimal
    depths: dict = field(default_factory=dict)
    observed: dict = field(default_factory=dict)


class PaperBroker:
    def __init__(self,path,market,*,slip_ticks=0,fee=None):
        if type(slip_ticks) is not int or not 0<=slip_ticks<=100:
            raise ValueError("Invalid slippage ticks")
        self.slip_ticks,self.fee=slip_ticks,fee
        self.path=path
        self.market=market
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS paper_orders(tag TEXT PRIMARY KEY,record TEXT NOT NULL)")
            db.commit()

    def bind_account(self,client):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS paper_owner (singleton INTEGER PRIMARY KEY CHECK(singleton=1), client TEXT NOT NULL)")
            db.execute("INSERT OR IGNORE INTO paper_owner VALUES (1,?)",(client,))
            if db.execute("SELECT client FROM paper_owner").fetchone()[0]!=client:
                raise ValueError("Paper book belongs to another account")

    def order_book(self):
        with closing(sqlite3.connect(self.path)) as db:
            return [json.loads(r[0]) for r in db.execute("SELECT record FROM paper_orders ORDER BY rowid")]

    def positions(self):
        book={}
        for order in self.order_book():
            for fill in order["fills"]:
                key=order["contract"]
                book[key]=book.get(key,0)+fill["units"]
        return {k:v for k,v in book.items() if v}

    def place_order(self,tag,step,at):
        contract=step["contract"]
        key=contract["key"]
        units=step["units"]
        limit=Decimal(step["limit"])
        result=dict(tag=tag,id=uuid4().hex,contract=key,units=units,status="rejected",fills=[])
        level=self.market.levels.get(key)
        observed = self.market.observed.get(key, self.market.at)
        age = (at - observed).total_seconds()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            prior = db.execute("SELECT record FROM paper_orders WHERE tag=?", (tag,)).fetchone()
            if prior:
                return json.loads(prior[0])
            if level and 0 <= age <= 10 and level[0] <= level[1]:
                self._match(db, result, contract, level, observed, limit, at)
            db.execute("INSERT INTO paper_orders VALUES (?,?)", (tag, json.dumps(result)))
        return result

    def _match(self, db, order, contract, level, observed, limit, at):
        key, units = order["contract"], order["units"]
        buy = units > 0
        bid, ask, bid_size, ask_size = level
        bids, asks = self.market.depths.get(key, (None, None))
        ladder = levels_at_best(asks, ask, ask_size, buy=True) if buy else levels_at_best(bids, bid, bid_size, buy=False)
        sign = 1 if buy else -1
        slip = sign * self.slip_ticks * Decimal(contract["tick"])
        available = [(p+slip, n) for p,n in ladder if p+slip > 0 and (p+slip-limit)*sign <= 0]
        if not available:
            return
        stamp = observed.isoformat()
        records = (json.loads(r[0]) for r in db.execute("SELECT record FROM paper_orders"))
        used = sum(abs(f["units"]) for r in records if r.get("observation")==stamp and r["contract"]==key
                   and (r["units"]>0)==buy for f in r["fills"])
        quantity = min(abs(units), max(0, sum(n for _,n in available)-used))
        quantity -= quantity % contract["lot"]
        order.update(observation=stamp, status="cancelled")
        if not quantity:
            return
        fills = sweep(available, quantity, used=used)
        turnover = sum(p*n for p,n in fills)
        fee = self.fee(at, contract, sign*quantity, turnover/quantity) if self.fee else 0
        for i,(price,n) in enumerate(fills):
            order["fills"].append(dict(id=uuid4().hex, units=sign*n, price=str(price),
                                       fee=str(fee if i==0 else 0), at=at.isoformat()))
        if quantity == abs(units):
            order["status"] = "complete"
