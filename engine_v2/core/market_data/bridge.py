"""Translate read-only WebSocket market ticks into recorder events and an atomic shared paper feed."""
from datetime import datetime,timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import tempfile
from zoneinfo import ZoneInfo

from .models import manifest,validate_event
from .storage import connect,save_manifest,append

IST=ZoneInfo("Asia/Kolkata")


def moment(value):
    at=value if isinstance(value,datetime) else datetime.fromisoformat(value.replace("Z","+00:00"))
    return (at if at.tzinfo else at.replace(tzinfo=IST)).astimezone(timezone.utc)


def atomic(path,value):
    name=None
    try:
        with tempfile.NamedTemporaryFile(mode="w",dir=path.parent,delete=False) as f:
            name=f.name
            json.dump(value,f,allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name,path)
    finally:
        if name and os.path.exists(name):
            os.unlink(name)


class SharedFeed:
    def __init__(self,master,spool,output,facts,*,reference=None):
        self.header,self.ids=manifest(master)
        self.contracts={int(c["feed_id"]):c for c in self.header["contracts"]}
        if not 0<len(self.contracts)<=9000 or len(self.contracts)!=len(self.ids):
            raise ValueError("Invalid ticker universe")
        self.db=connect(spool)
        save_manifest(self.db,self.header)
        self.seq=self.db.execute("SELECT coalesce(max(seq),-1)+1 FROM events WHERE session=?",(self.header["session"],)).fetchone()[0]
        self.output,self.facts=Path(output),facts
        self.reference=reference
        self.latest={}
        self.last_publication=None
        self.expected={}
        self.strike_universe={}
        for contract in self.contracts.values():
            if contract["type"]!="SPOT":
                key=contract["underlying"]
                self.expected[key]=self.expected.get(key,0)+1
                expiry=self.strike_universe.setdefault(key,{}).setdefault(contract["expiry"],{"PE":[],"CE":[]})
                expiry[contract["type"]].append(contract["strike"])
        self.active=False
        self.start,self.end=map(moment,(self.header["open"],self.header["close"]))

    def close(self):
        self.db.close()

    def event(self,kind,at,received,**values):
        raw=dict(kind=kind,seq=self.seq,timestamp=at.isoformat(),received_at=received.isoformat(),**values)
        row=validate_event(raw,self.header,self.ids)
        append(self.db,self.header["session"],row)
        self.seq+=1
        return row

    def connected(self,at):
        self.latest.clear()
        self.active=True
        if self.start<=at<=self.end:
            with self.db:
                self.db.execute("BEGIN")
                self.event("connected",at,at)
                for c in self.contracts.values():
                    self.event("subscribed",at,at,contract=c["id"])
        self.publish(at)

    def disconnected(self,at):
        self.latest.clear()
        self.active=False
        if self.start<=at<=self.end:
            self.event("disconnected",at,at)
        self.publish(at)

    def ticks(self,ticks,received):
        if not self.active or not self.start<=received<=self.end:
            return
        with self.db:
            self.db.execute("BEGIN")
            self.record_ticks(ticks,received)
        if self.last_publication is None or (received-self.last_publication).total_seconds()>=.5:
            self.publish(received)
            self.last_publication=received

    def record_ticks(self,ticks,received):
        for tick in ticks:
            c=self.contracts.get(tick.get("instrument_token"))
            if c is None or not tick.get("exchange_timestamp"):
                continue
            at=moment(tick["exchange_timestamp"])
            if at>received or not self.start<=at<=self.end:
                continue
            try:
                values={"contract":c["id"],"last":str(tick["last_price"])}
                if c["type"]=="SPOT":
                    row=self.event("spot",at,received,**values)
                else:
                    for key,side in (("bid","buy"),("ask","sell")):
                        levels=[{"price":str(r["price"]),"size":r["quantity"]} for r in tick["depth"][side]
                                if r["quantity"]>0 and Decimal(str(r["price"]))>0]
                        values[key+"s"]=levels
                        values[key],values[key+"_size"]=levels[0]["price"],levels[0]["size"]
                    row=self.event("quote",at,received,**values)
                if c["id"] not in self.latest or self.latest[c["id"]]["timestamp"]<=row["timestamp"]:
                    self.latest[c["id"]]=row
            except (ValueError,TypeError,ArithmeticError,KeyError,IndexError):
                # A malformed tick cannot keep an old contract eligible.
                self.latest.pop(c["id"],None)

    def publish(self,at):
        try:
            facts=self.facts()
            fresh=0<=(at-moment(facts["at"])).total_seconds()<=10
        except (ValueError,OSError,KeyError,TypeError):
            facts,fresh={},False
        symbols={}
        for c in self.contracts.values():
            obs=self.latest.get(c["id"])
            if not obs or (at-moment(obs["timestamp"])).total_seconds()>10:
                continue
            key=c["underlying"]
            cfg=facts.get("symbols",{}).get(key,{})
            record=symbols.setdefault(key,dict(contracts=[],units=cfg.get("units",0),required=cfg.get("required","0"),
                    pre_expiry=cfg.get("pre_expiry"),blocked_sides=cfg.get("blocked_sides",[]),
                    guards_verified=fresh and cfg.get("guards_verified") is True))
            if c["type"]=="SPOT":
                record.update(spot=obs["last"],spot_at=moment(obs["timestamp"]).isoformat())
                continue
            freeze=c.get("freeze",cfg.get("freeze",{}).get(c["id"]))
            if type(freeze) is not int or freeze<c["lot"]:
                record["guards_verified"]=False
                continue
            contract=dict(key=c["id"],kind=c["type"],expiry=c["expiry"],strike=c["strike"],tick=c["tick"],
                          lot=c["lot"],freeze=freeze,last=obs["last"],at=moment(obs["timestamp"]).isoformat())
            contract.update({k:obs[k] for k in ("bid","ask","bid_size","ask_size","bids","asks")})
            record["contracts"].append(contract)
        for key,record in symbols.items():
            expected=self.expected.get(key,0)
            record["strike_universe"]=self.strike_universe.get(key,{})
            record["chain_complete"]=len(record["contracts"])==expected
            record["guards_verified"] &= record["chain_complete"]
        symbols={k:v for k,v in symbols.items() if v.get("spot") and v["contracts"]}
        atomic(self.output,dict(reference=self.reference,at=at.isoformat(),trading_day=self.active and self.start<=at<=self.end,
                                available=facts.get("available","0") if fresh else "0",symbols=symbols))
