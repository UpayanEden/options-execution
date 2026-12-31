"""Run a queued option replay against a pinned, normalized vendor dataset and a research-only database."""
import argparse
from datetime import date, datetime, timezone
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from uuid import uuid4
from zoneinfo import ZoneInfo

from .analytics import charges, metrics, replay_events
from ..core.broker.paper import PaperBroker, MarketSnapshot
from ..core.orders.gateway import AccountGateway
from ..core.orders.store import account_session,one
from ..run_instances import load_market,tick,parse_settings
from ..runners import Lease

IST=ZoneInfo("Asia/Kolkata")


def code_version():
    root=Path(__file__).resolve().parents[1]
    files=sorted(root.rglob("*.py"))+[Path(__file__).with_name("rates.json")]
    digest=hashlib.sha256()
    for path in files:
        digest.update(path.relative_to(root).as_posix().encode()+b"\0"+path.read_bytes()+b"\0")
    return digest.hexdigest()


def dataset(index, name):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}",name):
        raise ValueError("Invalid dataset name")
    root=Path(index).resolve()
    folder=(root/name).resolve()
    if folder.parent!=root:
        raise ValueError("Invalid dataset path")
    meta=json.loads((folder/"manifest.json").read_text())
    if meta["source"] not in ("vendor","recorder") or meta.get("modelled",True):
        raise ValueError("Recorded option history is required")
    # Both session calendar and the immutable observation bytes belong to the version.
    version=hashlib.sha256((folder/"manifest.json").read_bytes()).hexdigest()
    return folder,meta,version


def observations(folder,meta,run):
    # Verify content before allowing the strategy to observe the first price.
    path=folder/"observations.jsonl"
    with path.open("rb") as f:
        digest=hashlib.sha256()
        for chunk in iter(lambda:f.read(1048576),b""):
            digest.update(chunk)
        if digest.hexdigest()!=meta["sha256"]:
            raise ValueError("Dataset contents changed")
        f.seek(0)
        sessions={date.fromisoformat(k):tuple(datetime.fromisoformat(s) for s in pair)
                  for k,pair in meta["sessions"].items() if run["start_day"]<=date.fromisoformat(k)<=run["end_day"]}
        if (not sessions or date.fromisoformat(meta["calendar_from"])>run["start_day"]
                or date.fromisoformat(meta["calendar_through"])<run["end_day"]):
            raise ValueError("Missing exchange calendar")
        observed={}
        for line in f:
            r=json.loads(line)
            now=datetime.fromisoformat(r["at"])
            if now.tzinfo is None:
                raise ValueError("Missing time zone")
            day=now.astimezone(IST).date()
            if day not in sessions:
                continue
            start,end=sessions[day]
            if not start<=now<=end or not r["trading_day"]:
                raise ValueError("Observation outside exchange session")
            if (now-observed.get(day,start)).total_seconds()>60 or not set(run["symbols"])<=r["symbols"].keys():
                raise ValueError("Missing price history")
            for symbol in run["symbols"]:
                raw=r["symbols"][symbol]
                if not raw.get("contracts") or "guards_verified" not in raw or "blocked_sides" not in raw:
                    raise ValueError("Missing option or eligibility history")
                for row in raw["contracts"]:
                    if (date.fromisoformat(row["expiry"])<day or
                        not 0<=(now-datetime.fromisoformat(row["at"])).total_seconds()<=10):
                        raise ValueError("Expired contract or unavailable quote")
            observed[day]=now
            yield r
        if any(day not in observed or (end-observed[day]).total_seconds()>60 for day,(_,end) in sessions.items()):
            raise ValueError("Missing sessions or closing observations")


def simulate(dsn,run,events,work):
    import psycopg
    from psycopg.types.json import Jsonb
    alias="DEMO"+uuid4().hex[:12].upper()
    instance=uuid4()
    parse_settings(run["settings"])
    with psycopg.connect(dsn) as db:
        if db.info.dbname!="desk_research":
            raise ValueError("A dedicated desk_research database is required")
        db.execute("INSERT INTO desk_v2.accounts(client_id,credentials) VALUES (%s,%s)",(alias,b""))
        db.execute("INSERT INTO desk_v2.instances(id,client_id,strategy,settings,symbols,enabled) VALUES(%s,%s,'iron_condor',%s,%s,true)",
                   (instance,alias,Jsonb(run["settings"]),run["symbols"]))
        db.execute("INSERT INTO desk_v2.account_limits(client_id,daily_loss,capital,max_open,daily_loss_disabled,broker_capital) VALUES(%s,%s,%s,%s,%s,%s)",
                   (alias,*[run["risk"][k] for k in ("daily_loss","capital","max_open")],run["risk"].get("daily_loss_disabled",False),run["risk"].get("broker_capital",False)))
    lease=Lease(dsn,alias,instance,seconds=120)
    if not lease.acquire():
        raise ValueError("Research runner lease unavailable")
    clock=[datetime.now(timezone.utc)]
    def fee(at,contract,units,price):
        return sum(charges(at.astimezone(IST).date(),"options",units,price).values())
    broker=PaperBroker(Path(work)/"simulated.sqlite",MarketSnapshot(clock[0],{},Decimal(0),Decimal(0)),
                      slip_ticks=run["slip_ticks"],fee=fee)
    gw=AccountGateway(dsn,alias,broker,clock=lambda:clock[0],lease=lease)
    try:
        lease.recovered(gw)
        prices={symbol:[] for symbol in run["symbols"]}
        def evaluate(row):
            if not lease.heartbeat():
                raise ValueError("Research lease lost")
            clock[0]=datetime.fromisoformat(row["at"])
            for symbol in prices:
                prices[symbol].append([row["at"],row["symbols"][symbol]["spot"]])
            planned=[]
            tick(gw,lease,row,clock[0],dispatch=lambda group,symbol:planned.append((group,symbol)))
            return planned
        def fill(previous,row):
            group,symbol=previous
            clock[0]=datetime.fromisoformat(row["at"])
            load_market(gw,row,symbol,clock[0])
            if gw.drain(group)!="DONE":
                raise ValueError("A simulated fill needs reconciliation")
        remaining=replay_events(events,evaluate,fill)
        with account_session(dsn,alias) as db:
            fills=db.execute("""SELECT p.symbol,p.state,g.operation,g.payload->>'reason' AS reason,e.position_id,
                e.contract,e.units,e.price,e.realized,e.fee,e.at_time FROM executions e JOIN trade_positions p
                ON p.id=e.position_id JOIN order_steps s ON s.tag=e.tag AND s.client_id=e.client_id
                JOIN order_groups g ON g.id=s.group_id ORDER BY e.at_time,s.seq""").fetchall()
        grouped={}
        for x in fills:
            trade=grouped.setdefault(x["position_id"],dict(symbol=x["symbol"],net=Decimal(0),cost=Decimal(0),state=x["state"]))
            trade.update(day=x["at_time"].astimezone(IST).date().isoformat())
            trade["net"]+=x["realized"]-x["fee"]
            trade["cost"]+=x["fee"]
        trades=[v for v in grouped.values() if v["state"]=="CLOSED"]
        trades.sort(key=lambda r:r["day"])
        split=run["unseen_from"].isoformat()
        return dict(prices=prices,summary=metrics(trades),unseen=metrics([t for t in trades if t["day"]>=split]),
                    training=metrics([t for t in trades if t["day"]<split]),open_positions=len(grouped)-len(trades),
                    unfilled_decisions=len(remaining),fills=[{k:str(v) for k,v in r.items()} for r in fills],
                    fill_cost=str(sum(x["fee"] for x in fills)))
    finally:
        lease.release()


def process(dsn,research,client,index):
    from psycopg.types.json import Jsonb
    # A session-level job lock lasts through the simulation. A dead worker drops the lock;
    # the next worker starts the immutable run in a fresh isolated research account.
    with account_session(dsn,client) as db:
        job=one(db,"SELECT * FROM lab_runs WHERE status IN ('QUEUED','RUNNING') ORDER BY created LIMIT 1")
        if not job:
            return False
    import psycopg
    with psycopg.connect(dsn,autocommit=True) as guard:
        if not guard.execute("SELECT pg_try_advisory_lock(hashtextextended(%s,38))",(str(job["id"]),)).fetchone()[0]:
            return False
        with account_session(dsn,client) as db:
            if not db.execute("UPDATE lab_runs SET status='RUNNING' WHERE id=%s AND status IN ('QUEUED','RUNNING')",(job["id"],)).rowcount:
                return False
        try:
            folder,meta,version=dataset(index,job["dataset"])
            if version!=job["data_version"] or code_version()!=job["code_version"] or not job["risk"]:
                raise ValueError("Run provenance or account limits have changed")
            if job["strategy"]!="iron_condor":
                raise ValueError("Strategy is disabled")
            with tempfile.TemporaryDirectory() as work:
                result=simulate(research,job,observations(folder,meta,job),work)
            status="INCOMPLETE" if result["open_positions"] or result["unfilled_decisions"] else "DONE"
        except (ValueError,KeyError,TypeError,ArithmeticError,OSError):
            status,result="INCOMPLETE",{"message":"Coverage, risk inputs or execution evidence are incomplete."}
        with account_session(dsn,client) as db:
            db.execute("UPDATE lab_runs SET status=%s,result=%s WHERE id=%s",(status,Jsonb(result),job["id"]))
        return True


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account",required=True)
    parser.add_argument("--datasets",required=True)
    args=parser.parse_args()
    process(os.environ["DESK_GATEWAY_URL"],os.environ["DESK_RESEARCH_URL"],args.account,args.datasets)
