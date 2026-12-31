"""Account-scoped PostgreSQL journal. Broker I/O never occurs in these functions."""
from contextlib import contextmanager
from decimal import Decimal
from zoneinfo import ZoneInfo

from ..ledger.fills import apply_fill


@contextmanager
def account_session(dsn,client):
    import psycopg
    from psycopg.rows import dict_row
    with psycopg.connect(dsn,autocommit=True,row_factory=dict_row) as db:
        db.execute("SET ROLE desk_gateway")
        db.execute("SET search_path=desk_v2,pg_catalog")
        db.execute("SELECT set_config('desk.gateway_account',%s,false)",(client,))
        db.execute("SELECT pg_advisory_lock(hashtextextended(%s,29))",("desk-gateway/"+client,))
        yield db


def one(db,query,args=()):
    return db.execute(query,args).fetchone()


def inventory(db,position):
    return {r["contract"]:(r["spec"],r["units"]) for r in db.execute(
        "SELECT contract,spec,units FROM inventory WHERE position_id=%s AND units<>0",(position,))}


def alert(db,pos,at,reason):
    db.execute("""UPDATE trade_positions SET state='NEEDS_RECON',reviewed_rev=NULL WHERE id=%s""",(pos["id"],))
    db.execute("""INSERT INTO recon_blocks VALUES (%s,%s,%s,%s,%s)
        ON CONFLICT(client_id,symbol,mode) DO UPDATE SET detail=excluded.detail""",
        (pos["client_id"],pos["symbol"],pos["mode"],at,reason))
    db.execute("INSERT INTO gateway_events(client_id,position_id,at_time,kind,detail) VALUES (%s,%s,%s,'NEEDS_RECON',%s)",
               (pos["client_id"],pos["id"],at,reason))


def reserve(db,client,bucket,at):
    caps={"order":10,"quote":1,"historical":3,"other":10}
    if bucket not in caps:
        raise ValueError("Unknown request category")
    day=at.astimezone(ZoneInfo("Asia/Kolkata")).replace(hour=0,minute=0,second=0,microsecond=0)
    row=one(db,"""SELECT count(*) FILTER (WHERE at_time>%s::timestamptz-interval '1 second') AS sec,
        count(*) FILTER (WHERE at_time>%s::timestamptz-interval '1 minute') AS minute,
        count(*) FILTER (WHERE at_time>=%s) AS day FROM request_budget
        WHERE client_id=%s AND bucket=%s AND at_time >= least(%s::timestamptz-interval '1 minute',%s)""",
        (at,at,day,client,bucket,at,day))
    if row["sec"]>=caps[bucket] or (bucket=="order" and (row["minute"]>=400 or row["day"]>=5000)):
        return False
    db.execute("INSERT INTO request_budget VALUES (%s,%s,%s)",(client,bucket,at))
    return True


def check_risk(db,client,mode,op,position,market,at):
    if op=="enter" and one(db,"SELECT feed_session_invalid() AS expired")["expired"]:
        raise ValueError("Shared Kite session has expired")
    if op=="exit":
        return
    required,available=market.required,market.available
    if not all(x.is_finite() and x>=0 for x in (required,available)) or required>available:
        raise ValueError("Insufficient or unavailable margin")
    if not 0<=(at-market.at).total_seconds()<=10:
        raise ValueError("Market snapshot is stale")
    limits=one(db,"SELECT * FROM account_limits WHERE client_id=%s",(client,))
    if not limits:
        raise ValueError("Set account limits before trading")
    totals=one(db,"""SELECT count(*) AS n,coalesce(sum(margin),0) AS used,
         coalesce(sum(margin) FILTER(WHERE state<>'OPEN' AND state<>'SIDE_FLAT'),0) AS pending FROM trade_positions
         WHERE mode=%s AND state<>'CLOSED' AND id IS DISTINCT FROM %s""",(mode,position))
    if limits["broker_capital"]:
        # Live availability already reflects filled positions. Reserve unsettled groups as well.
        reserved = totals["pending"] if mode == "live" else totals["used"]
        capital_exceeded = reserved + required > available
    else:
        capital_exceeded = totals["used"] + required > limits["capital"]
    if totals["n"]+1>limits["max_open"] or capital_exceeded:
        raise ValueError("Account exposure limit reached")
    if limits["daily_loss_disabled"]:
        return
    pnl=one(db,"""SELECT count(*) FILTER(WHERE coalesce(e.fee,c.amount) IS NULL) AS pending,
        coalesce(sum(e.realized-coalesce(e.fee,c.amount)),0) AS value FROM executions e
        LEFT JOIN confirmed_execution_charges c USING(client_id,mode,broker_id,trade_id)
        WHERE e.mode=%s AND (e.at_time AT TIME ZONE 'Asia/Kolkata')::date=%s""",
        (mode,at.astimezone(ZoneInfo("Asia/Kolkata")).date()))
    if pnl["pending"]:
        raise ValueError("Daily loss cannot be verified while fill charges are pending")
    if pnl["value"]<=-limits["daily_loss"]:
        raise ValueError("Daily loss limit reached")


def post_fills(db,pos,step,order):
    from psycopg.types.json import Jsonb
    from datetime import datetime
    spec=step["spec"]
    contract=spec["contract"]
    units=spec["units"]
    fills=order["fills"]
    if order["contract"]!=contract["key"] or order["units"]!=units or not order.get("id"):
        raise ValueError("Broker order does not match intent")
    if len({f["id"] for f in fills})!=len(fills) or sum(abs(f["units"]) for f in fills)>abs(units):
        raise ValueError("Inconsistent cumulative fills")
    for f in fills:
        quantity=f["units"]
        price=Decimal(f["price"])
        fee=Decimal(f["fee"]) if f["fee"] is not None else None
        if fee is None and pos["mode"] != "live":
            raise ValueError("Missing paper execution fee")
        instant=datetime.fromisoformat(f["at"])
        if not f["id"] or type(quantity) is not int or units*quantity<=0 or instant.tzinfo is None:
            raise ValueError("Invalid broker execution")
        if not price.is_finite() or price<=0 or (fee is not None and (not fee.is_finite() or fee<0)):
            raise ValueError("Invalid execution economics")
        if (price-Decimal(spec["limit"]))*quantity>0:
            raise ValueError("Execution outside authorized limit")
        old=one(db,"SELECT * FROM executions WHERE client_id=%s AND mode=%s AND broker_id=%s AND trade_id=%s",
                (pos["client_id"],pos["mode"],order["id"],f["id"]))
        if old:
            if (old["tag"],old["units"],old["price"],old["fee"],old["at_time"])!=(step["tag"],quantity,price,fee,instant):
                raise ValueError("Conflicting duplicate fill")
            continue
        prior=one(db,"SELECT units,basis FROM inventory WHERE position_id=%s AND contract=%s",(pos["id"],contract["key"]))
        net,basis,realized=apply_fill(prior["units"] if prior else 0,prior["basis"] if prior else Decimal(0),
                                     quantity,price)
        db.execute("INSERT INTO executions VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",(
            pos["client_id"],pos["mode"],order["id"],f["id"],step["tag"],pos["id"],contract["key"],quantity,price,fee,realized,instant))
        db.execute("""INSERT INTO inventory VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT(client_id,position_id,contract)
                   DO UPDATE SET units=excluded.units,basis=excluded.basis""",
                   (pos["client_id"],pos["id"],contract["key"],Jsonb(contract),net,basis))
    recorded=one(db,"SELECT coalesce(sum(abs(units)),0) AS units FROM executions WHERE tag=%s",(step["tag"],))
    if recorded["units"]!=sum(abs(f["units"]) for f in fills):
        raise ValueError("Broker cumulative fill book has regressed")
    return recorded["units"]
