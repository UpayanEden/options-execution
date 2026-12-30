"""Export an account's recorded paper activity from PostgreSQL without broker or client identifiers."""
import argparse
from datetime import date,datetime,time,timedelta
from decimal import Decimal
import json
import os
from pathlib import Path
from uuid import UUID
from .daily_comparison import IST,validate


def export(dsn,client,instance,day,version,coverage):
    import psycopg
    from psycopg.rows import dict_row
    start=datetime.combine(day,time.min,IST)
    end=start+timedelta(days=1)
    with psycopg.connect(dsn,row_factory=dict_row) as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        db.execute("SET LOCAL ROLE desk_gateway")
        db.execute("SET LOCAL search_path=desk_v2,pg_catalog")
        db.execute("SELECT set_config('desk.gateway_account',%s,true)",(client,))
        if not db.execute("SELECT 1 FROM instances WHERE id=%s AND strategy IN ('condor','iron_condor')",(instance,)).fetchone():
            raise ValueError("Unknown instance")
        groups=db.execute("""WITH positions AS (
             SELECT p.*,s.spec->'contract'->>'expiry' AS expiry FROM trade_positions p
             JOIN order_groups g ON g.position_id=p.id AND g.operation='enter'
             JOIN order_steps s ON s.group_id=g.id AND s.seq=0 WHERE p.instance_id=%s AND p.mode='paper'
        ), cycles AS (SELECT *,row_number() OVER(PARTITION BY symbol,expiry,(opened AT TIME ZONE 'Asia/Kolkata')::date
             ORDER BY opened,id) cycle_no FROM positions), numbered AS (
             SELECT g.*,p.opened,p.symbol,p.expiry,p.cycle_no,row_number() OVER(PARTITION BY g.position_id,g.operation
             ORDER BY g.created,g.id) AS occurrence FROM order_groups g JOIN cycles p ON g.position_id=p.id)
        SELECT n.* FROM numbered n WHERE (created>=%s AND created<%s) OR EXISTS(
             SELECT FROM executions e JOIN order_steps s ON s.tag=e.tag AND s.client_id=e.client_id
             WHERE s.group_id=n.id AND e.at_time>=%s AND e.at_time<%s) ORDER BY n.created,n.id""",
             (instance,start,end,start,end)).fetchall()
        actions=[]
        for g in groups:
            legs=db.execute("""SELECT s.spec,s.state,e.units,e.price,e.realized,e.fee,e.at_time
                 FROM order_steps s LEFT JOIN executions e ON e.tag=s.tag AND e.client_id=s.client_id
                 AND e.at_time>=%s AND e.at_time<%s WHERE s.group_id=%s ORDER BY s.seq,e.at_time,e.trade_id""",
                 (start,end,g["id"])).fetchall()
            fills=[r for r in legs if r["at_time"] is not None]
            at=g["created"] if start<=g["created"]<end else min(r["at_time"] for r in fills)
            seq=[dict(kind=r["spec"]["contract"]["kind"],strike=r["spec"]["contract"]["strike"],
                      units=r["units"] if r["at_time"] else r["spec"]["units"],
                      price=str(r["price"]) if r["at_time"] else None) for r in legs if r["at_time"] or r["state"]!="READY"]
            terminal=g["state"]=="DONE"
            actions.append(dict(symbol=g["symbol"],expiry=g["expiry"],
                cycle=f"{g['opened'].astimezone(IST).date()}/{g['cycle_no']}",action=g["operation"],
                occurrence=g["occurrence"],state=g["state"],at=at.isoformat(),sequence=seq,
                realized=str(sum((r["realized"] for r in fills),Decimal(0))) if terminal else None,
                fees=str(sum((r["fee"] for r in fills),Decimal(0))) if terminal else None))
    journal=dict(date=day.isoformat(),mode="paper",complete=coverage and all(a["state"]=="DONE" for a in actions),
                 strategy_version=version,actions=actions)
    validate(journal,"paper")
    return journal


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--instance",type=UUID,required=True)
    parser.add_argument("--day",type=date.fromisoformat,required=True)
    parser.add_argument("--version",required=True)
    parser.add_argument("--output",type=Path,required=True)
    parser.add_argument("--coverage-verified",action="store_true")
    args=parser.parse_args()
    try:
        report=export(os.environ["DESK_GATEWAY_URL"],os.environ["DESK_ACCOUNT"],args.instance,args.day,
                      args.version,args.coverage_verified)
        with args.output.open("x") as dest:
            json.dump(report,dest,indent=2)
    except Exception:
        parser.exit(1,"Unable to export paper observations. Verify scope, date and destination.\n")
    print(f"Exported {len(report['actions'])} paper actions.")
