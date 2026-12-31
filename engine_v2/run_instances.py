"""Supervise account-bound strategy instances using the shared market snapshot."""
import argparse
from dataclasses import fields
from datetime import date, datetime, timezone
from decimal import Decimal
import json
import multiprocessing
import os
from pathlib import Path
import time

from .core.broker.paper import MarketSnapshot, PaperBroker
from .core.orders.gateway import AccountGateway, ReadBudgetExhausted
from .core.orders.plan import Instrument
from .core.orders.market_guard import reference_allows
from .core.orders.store import account_session, one
from .runners import Lease, LeaseLost, supervise
from .settings import server_settings
from .strategies.iron_condor.premium import original_premium
from .strategies.iron_condor.policy import Condor, Context, Position, Quote, Settings


def parse_settings(raw):
    values = dict(raw)
    values.pop("profit_target", None)  # Retired V1 parameter in persisted instance settings.
    for field in fields(Settings):
        k = field.name
        if k not in values or values[k] is None:
            continue
        if isinstance(field.default, Decimal) or k == "wing_points":
            values[k] = Decimal(str(values[k]))
        if k == "pinned":
            values[k] = date.fromisoformat(values[k])
    return Settings(**values)


def current_position(db, pos):
    rows=db.execute("SELECT spec,units FROM inventory WHERE position_id=%s AND units<>0",(pos["id"],)).fetchall()
    roles={}
    for row in rows:
        spec=row["spec"]
        role=("long_" if row["units"]>0 else "short_")+{"PE":"put","CE":"call"}[spec["kind"]]
        if role in roles:
            raise ValueError("Ambiguous condor inventory")
        roles[role]=(spec["key"],spec["expiry"],abs(row["units"]))
    put = {"short_put", "long_put"}
    call = {"short_call", "long_call"}
    flat_side = None
    if pos["state"] == "SIDE_FLAT" and set(roles) in (put, call):
        flat_side = "CALL" if set(roles) == put else "PUT"
    elif set(roles) != put | call:
        raise ValueError("Inventory requires operator reconciliation")
    sizes = {(expiry, units) for _, expiry, units in roles.values()}
    if len(sizes) != 1:
        raise ValueError("Inconsistent expiry or quantity")
    expiry, units = sizes.pop()
    running = one(db, "SELECT -sum(units*price) AS cash FROM executions WHERE position_id=%s",
                  (pos["id"],))["cash"]
    entry = db.execute("""SELECT s.spec->'contract'->>'kind' AS kind, e.units, e.price
        FROM executions e JOIN order_steps s ON s.client_id=e.client_id AND s.tag=e.tag
        JOIN order_groups g ON g.id=s.group_id WHERE e.position_id=%s
        AND g.operation='enter' AND g.state='DONE'""", (pos["id"],)).fetchall()
    expected = one(db, """SELECT -sum((s.spec->>'units')::bigint) AS units
        FROM order_steps s JOIN order_groups g ON g.id=s.group_id
        WHERE g.position_id=%s AND g.operation='enter' AND g.state='DONE'
          AND s.spec->'contract'->>'kind'='PE' AND (s.spec->>'units')::bigint<0""", (pos["id"],))
    fills = [(("long_" if r["units"] > 0 else "short_") + {"PE":"put","CE":"call"}[r["kind"]],
              r["units"], r["price"]) for r in entry]
    opening = original_premium(fills, int(expected["units"] or 0))
    keys = {role: roles[role][0] if role in roles else "" for role in put | call}
    return Position(pos["state"], date.fromisoformat(expiry), units, **keys, flat_side=flat_side,
                    running_cash=running, opening_cash=opening)


def read_depth(row, side):
    if side not in row:
        return None  # Older observations carry only top-of-book price and size.
    return tuple((Decimal(str(level["price"])), level["size"]) for level in row[side])


def load_market(gateway, snapshot, symbol, now):
    source_at=datetime.fromisoformat(snapshot["at"])
    if source_at.tzinfo is None or not 0 <= (now-source_at).total_seconds() <= 10:
        raise ValueError("Stale feed")
    raw=snapshot["symbols"][symbol]
    quotes={}
    for r in raw["contracts"]:
        contract=Instrument(r["key"],symbol,r["kind"],r["expiry"],Decimal(r["strike"]),
                            r["lot"],r["freeze"],Decimal(r["tick"]))
        contract.validate()
        quote=Quote(contract,Decimal(r["bid"]),Decimal(r["ask"]),r["bid_size"],r["ask_size"],
                    datetime.fromisoformat(r["at"]),read_depth(r,"bids"),read_depth(r,"asks"))
        if quote.usable(now):
            quotes[contract.key]=quote
    levels={k:(q.bid,q.ask,q.bid_size,q.ask_size) for k,q in quotes.items()}
    if gateway.execution_mode == "paper":
        gateway.broker.market=MarketSnapshot(source_at,levels,Decimal(snapshot["available"]),Decimal(raw["required"]),
                                     {k:(q.close_depth(False),q.close_depth(True)) for k,q in quotes.items()},
                                     {k:q.at for k,q in quotes.items()})
    return quotes


def tick(gateway, lease, snapshot, now, *, dispatch=None):
    """Use the instance's persisted stock list, configuration, fills and positions."""
    source_at=datetime.fromisoformat(snapshot["at"])
    if source_at.tzinfo is None or not 0 <= (now-source_at).total_seconds() <= 10:
        return "STALE"
    with account_session(gateway.dsn,gateway.client) as db:
        config=one(db,"SELECT * FROM instances WHERE id=%s",(lease.instance,))
        if config["lab_run"]:
            from .backtest.jobs import code_version
            pinned=one(db,"SELECT code_version FROM lab_runs WHERE id=%s",(config["lab_run"],))
            if not pinned or pinned["code_version"]!=code_version():
                return "VERSION_UNAVAILABLE"
        positions=db.execute("""SELECT * FROM trade_positions WHERE instance_id=%s AND mode=%s
                               AND state<>'CLOSED' ORDER BY opened""",(lease.instance,gateway.execution_mode)).fetchall()
        state=one(db,"SELECT * FROM runner_state WHERE instance_id=%s",(lease.instance,))
        account=one(db,"SELECT mode FROM accounts WHERE client_id=%s",(gateway.client,))
        new_mode="live" if account["mode"]=="live" and config["approved_live"] else "paper"
        current=[(p["symbol"],p["id"],current_position(db,p)) for p in positions if p["state"] in ("OPEN","SIDE_FLAT")]
    if config["strategy"] not in {"iron_condor","condor"}:
        return "DISABLED"
    selected=set(config["symbols"]) if state["allow_entries"] and state["reconciled"] and gateway.execution_mode==new_mode else set()
    current.extend((symbol,None,None) for symbol in sorted(selected-{p["symbol"] for p in positions}))
    for symbol,position_id,position in current:
        raw=snapshot["symbols"].get(symbol)
        if not raw:
            continue
        quotes=load_market(gateway,snapshot,symbol,now)
        units = raw["units"]
        if position is None and symbol in config["entry_lots"]:
            expiry = config["settings"].get("pinned")
            sizes = {q.contract.lot for q in quotes.values() if q.contract.expiry == expiry}
            if len(sizes) != 1:
                continue
            units = config["entry_lots"][symbol] * sizes.pop()
        eligible=raw.get("guards_verified") is True
        if gateway.execution_mode=="live":
            # Actual account, lease, positions, basket margin and individual quotes
            # are rechecked inside the gateway on every live admission.
            eligible=state["reconciled"] and reference_allows(snapshot,symbol,now)
        ctx=Context(symbol,now,Decimal(raw["spot"]),datetime.fromisoformat(raw["spot_at"]),quotes,
                    parse_settings(config["settings"]),eligible,
                    units,snapshot["trading_day"] is True,
                    date.fromisoformat(raw["pre_expiry"]) if raw.get("pre_expiry") else None,position,
                    tuple(raw.get("blocked_sides",())), raw.get("strike_universe"))
        for decision in Condor().evaluate(ctx):
            key=f"{position_id or symbol}/{source_at.isoformat()}/{config['revision']}/{decision.operation}"
            group=gateway.plan(lease.instance,key,decision.operation,symbol,decision.legs,position=position_id,reason=decision.reason)
            if dispatch is None:
                gateway.drain(group.id)
            else:
                dispatch(group.id,symbol)
    return "MANAGING" if not state["allow_entries"] else "RUNNING"


def worker(dsn,client,instance,feed,book,*,live_factory=None):
    lease=Lease(dsn,client,instance)
    if not lease.acquire():
        return
    empty=MarketSnapshot(datetime.now(timezone.utc),{},Decimal(0),Decimal(0))
    gateway=AccountGateway(dsn,client,PaperBroker(book,empty),lease=lease)
    previous=None
    try:
        live = None
        generation = None
        gateways = {"paper": gateway}
        while lease.heartbeat():
            try:
                with account_session(dsn,client) as db:
                    binding = one(db, """SELECT c.generation,EXISTS(SELECT FROM entry_retries r
                        JOIN order_groups g ON g.id=r.group_id WHERE g.instance_id=i.id AND r.state='WAITING') AS retry_waiting
                        FROM execution_connection() c
                        JOIN accounts a USING(client_id) JOIN instances i ON i.client_id=a.client_id
                        WHERE i.id=%s AND ((a.mode='live' AND i.approved_live) OR EXISTS(
                            SELECT FROM trade_positions p WHERE p.client_id=a.client_id AND p.mode='live' AND p.state<>'CLOSED'))""",
                        (instance,)) if live_factory else None
                    observed = binding["generation"] if binding else None
                    pending=db.execute("""SELECT g.id,p.symbol,p.mode FROM order_groups g JOIN trade_positions p
                          ON p.id=g.position_id WHERE g.instance_id=%s AND g.state='ACTIVE'
                          ORDER BY g.priority,g.created""",(instance,)).fetchall()
                if observed != generation:
                    gateways.pop("live", None)
                    live, generation = None, None
                    if observed is not None:
                        live = live_factory(lease)
                        generation = live.kite.generation
                        gateways["live"] = live
                # Confirm old SENDING tags before processing new intents, even after a feed outage.
                for group in pending:
                    owner=gateways.get(group["mode"])
                    if owner is not None:
                        owner.drain(group["id"],recover_only=True)
                if live is not None and binding and binding["retry_waiting"]:
                    from .core.orders.retry import poll_reviewed_retry
                    poll_reviewed_retry(live, json.loads(Path(feed).read_text()))
                ready=lease.recovered(gateway,live)
                raw=json.loads(Path(feed).read_text())
                at=datetime.now(timezone.utc)
                if ready:
                    for group in pending:
                        owner=gateways.get(group["mode"])
                        if owner is not None:
                            load_market(owner,raw,group["symbol"],at)
                            owner.drain(group["id"])
                status=tick(gateway,lease,raw,at) if ready else "NEEDS_RECON"
                if live is not None and ready:
                    status=tick(live,lease,raw,at)
            except LeaseLost:
                return
            except (OSError,ValueError,KeyError,TypeError,ArithmeticError,ReadBudgetExhausted):
                status="AWAITING_VERIFIED_DATA"
            if status!=previous:
                with account_session(dsn,client) as db, db.transaction():
                    from .runners import fence
                    fence(db,instance,lease)
                    db.execute("INSERT INTO runner_events(client_id,instance_id,kind,detail) VALUES(%s,%s,'HEALTH',%s)",
                               (client,instance,status))
                previous=status
            time.sleep(1)
    finally:
        lease.release()


def child_entry(*args, **kwargs):
    try:
        worker(*args, **kwargs)
    except Exception:
        # Broker/driver exceptions can contain account or session details.
        raise SystemExit("Strategy instance stopped; check its lease and feed status.") from None


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    identity = parser.add_mutually_exclusive_group(required=True)
    identity.add_argument("--account", help="Account for the paper-only supervisor")
    identity.add_argument("--kite-worker", action="store_true", help="Use the account bound to the database login")
    parser.add_argument("--feed",required=True,type=Path)
    parser.add_argument("--paper-book",required=True,type=Path)
    parser.add_argument("--status-file",type=Path)
    args=parser.parse_args()
    dsn=os.environ["DESK_GATEWAY_URL"]
    live_factory = None
    account = args.account
    if args.kite_worker:
        from .kite_worker import account_for_worker, build_gateway
        account = account_for_worker(dsn)
        live_factory = build_gateway
    children={}
    def factory(instance):
        return multiprocessing.get_context("spawn").Process(target=child_entry,
                    args=(dsn,account,instance,args.feed,args.paper_book), kwargs={"live_factory":live_factory})
    try:
        while True:
            with account_session(dsn,account) as db:
                if args.kite_worker:
                    db.execute("SELECT observe_flat_cutover()")
                desired=[r["id"] for r in db.execute("""SELECT i.id FROM instances i LEFT JOIN runner_state s ON s.instance_id=i.id
                    WHERE i.strategy IN ('condor','iron_condor') AND ((i.enabled AND coalesce(s.allow_entries,true)) OR EXISTS
                    (SELECT FROM trade_positions p WHERE p.instance_id=i.id AND p.state<>'CLOSED'))""")]
            supervise(children,desired,factory)
            for key in children.keys()-set(desired):
                proc=children.pop(key)
                proc.terminate()
                proc.join()
            if args.status_file:
                from .core.market_data.bridge import atomic
                atomic(args.status_file, dict(timestamp=time.time(), desired=len(desired),
                       running=sum(proc.is_alive() for proc in children.values()),
                       transport="kite" if args.kite_worker else "paper",
                       live_dispatch_enabled=server_settings().live_trading_enabled))
            time.sleep(1)
    finally:
        for child in children.values():
            if child.is_alive():
                child.terminate()
            child.join()


if __name__=="__main__":
    try:
        main()
    except Exception:
        raise SystemExit("Supervisor stopped; verify its account identity, database and storage.") from None
