from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D
import hashlib
import json
import os
from uuid import uuid4
import psycopg
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb
from engine_v2.backtest.jobs import code_version,dataset,process
from test_trading import setup_gateway


def test_vendor_job_replays_and_saves_exact_fills_and_unseen_stats(tmp_path):
    gw,_,_=setup_gateway(tmp_path)
    research=make_conninfo(gw.dsn,dbname="desk_research")
    folder=tmp_path/"vendor1"
    folder.mkdir()
    rows=[]
    sessions={}
    for day in ("2026-12-28","2026-12-29"):
        start=datetime.fromisoformat(day+"T04:00:00+00:00")
        sessions[day]=[start.isoformat(),(start+timedelta(seconds=4)).isoformat()]
        for n in range(5):
            at=(start+timedelta(seconds=n)).isoformat()
            contracts=[]
            for kind in ("PE","CE"):
                for strike in range(80,121,5):
                    short=strike in (95,105)
                    price=(D(6) if n<2 else D("2.15")) if short else D(2)
                    contracts.append(dict(key=f"{kind}{strike}",kind=kind,expiry="2026-12-30",strike=str(strike),
                        lot=5,freeze=50,tick=".05",bid=str(price),ask=str(price+D(".05")),bid_size=50,ask_size=50,at=at))
            raw=dict(contracts=contracts,spot="100",spot_at=at,units=5,required="100",guards_verified=(n==0 and day.endswith("29")),
                     pre_expiry="2026-12-29",blocked_sides=[])
            rows.append(dict(at=at,available="100000",trading_day=True,symbols={"DEMO":raw}))
    data=folder/"observations.jsonl"
    data.write_text("".join(json.dumps(r)+"\n" for r in rows))
    meta=dict(source="vendor",modelled=False,sessions=sessions,calendar_from="2026-12-28",calendar_through="2026-12-29",
              sha256=hashlib.sha256(data.read_bytes()).hexdigest())
    (folder/"manifest.json").write_text(json.dumps(meta))
    _,_,version=dataset(tmp_path,"vendor1")
    job=uuid4()
    with psycopg.connect(gw.dsn,autocommit=True) as db:
        db.execute("CREATE DATABASE desk_research TEMPLATE postgres")
        db.execute("""INSERT INTO desk_v2.lab_runs(id,client_id,strategy,settings,symbols,start_day,end_day,unseen_from,dataset,data_version,code_version,slip_ticks)
            VALUES (%s,%s,'iron_condor',%s,ARRAY['DEMO'],'2026-12-28','2026-12-29','2026-12-29','vendor1',%s,%s,0)""",
            (job,gw.client,Jsonb({"wing_points":"5","min_dte":0}),version,code_version()))
    assert process(gw.dsn,research,gw.client,tmp_path)
    with psycopg.connect(gw.dsn) as db:
        status,result=db.execute("SELECT status,result FROM desk_v2.lab_runs WHERE id=%s",(job,)).fetchone()
    assert status=="DONE",result
    assert result["summary"]["trades"]==1 and result["unseen"]["trades"]==1 and result["training"]["trades"]==0
    assert len(result["fills"])==8 and all(r["at_time"].endswith(("+00:00","+05:30")) for r in result["fills"])
    assert D(result["fill_cost"])>160 and all(r["reason"] for r in result["fills"])
