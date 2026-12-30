"""Durable simulated LIMIT/IOC fills at executable bid or ask, up to displayed size."""
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
import json
import sqlite3
from uuid import uuid4


@dataclass(frozen=True)
class MarketSnapshot:
    at: datetime
    levels: dict
    available: Decimal
    # Provider's peak margin requirement for the complete proposed action, in rupees.
    required: Decimal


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
        age=(at-self.market.at).total_seconds()
        if level and 0<=age<=10:
            bid,ask,bid_size,ask_size=level
            if all(x.is_finite() and x>0 for x in (ask,bid)) and bid<=ask:
                price,depth=(ask,ask_size) if units>0 else (bid,bid_size)
                price+=(1 if units>0 else -1)*self.slip_ticks*Decimal(contract["tick"])
                if price>0 and ((units>0 and price<=limit) or (units<0 and price>=limit)):
                    lots=contract["lot"]
                    # All intents drawing on the same observation share displayed depth.
                    side=1 if units>0 else -1
                    stamp=self.market.at.isoformat()
                    result["observation"]=stamp
                    result["status"]="cancelled"
                    with closing(sqlite3.connect(self.path)) as db, db:
                        db.execute("BEGIN IMMEDIATE")
                        prior=db.execute("SELECT record FROM paper_orders WHERE tag=?",(tag,)).fetchone()
                        if prior:
                            return json.loads(prior[0])
                        records=(json.loads(r[0]) for r in db.execute("SELECT record FROM paper_orders"))
                        used=sum(abs(f["units"]) for r in records if r.get("observation")==stamp and r["contract"]==key
                                 and (r["units"]>0)==(units>0) for f in r["fills"])
                        size=min(abs(units),max(0,depth-used)//lots*lots)
                        if size:
                            result["fills"]=[dict(id=uuid4().hex,units=side*size,price=str(price),fee=str(self.fee(at,contract,side*size,price) if self.fee else 0),at=at.isoformat())]
                            result["status"]="complete" if size==abs(units) else "cancelled"
                        db.execute("INSERT INTO paper_orders VALUES (?,?)",(tag,json.dumps(result)))
                    return result
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT OR IGNORE INTO paper_orders VALUES (?,?)",(tag,json.dumps(result)))
            return json.loads(db.execute("SELECT record FROM paper_orders WHERE tag=?",(tag,)).fetchone()[0])
