"""Check a reviewed partial entry against its saved strategy and a single feed snapshot."""
import argparse
from datetime import datetime, timezone
from decimal import Decimal
import json
import os
from pathlib import Path

from engine_v2.core.orders.reviewed_entry import reviewed_entry_prices
from engine_v2.core.orders.store import account_session
from engine_v2.kite_worker import account_for_worker
from engine_v2.run_instances import parse_settings


def preview(symbol, contracts, units, floor):
    dsn = os.environ["DESK_GATEWAY_URL"]
    client = account_for_worker(dsn)
    with account_session(dsn, client) as db, db.transaction():
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        groups = db.execute("""SELECT p.id,g.id AS group_id,i.settings
            FROM trade_positions p JOIN instances i ON i.id=p.instance_id
            JOIN order_groups g ON g.position_id=p.id
            WHERE p.client_id=%s AND p.symbol=%s AND p.mode='live' AND p.state='NEEDS_RECON'
              AND p.reviewed_rev=p.rev AND i.strategy='iron_condor'
              AND g.operation='enter' AND g.state='NEEDS_RECON'
              AND EXISTS (SELECT FROM gateway_events v WHERE v.client_id=p.client_id
                  AND v.position_id=p.id AND v.kind='PARTIAL_ENTRY_REVIEW')""", (client,symbol)).fetchall()
        if len(groups) != 1:
            raise ValueError("Expected one reviewed partial entry")
        group = groups[0]
        steps = db.execute("""SELECT seq,state,spec,tag FROM order_steps
                              WHERE group_id=%s ORDER BY seq""",(group["group_id"],)).fetchall()
        fills = db.execute("""SELECT tag,contract,units,price FROM executions
                              WHERE position_id=%s AND mode='live'""",(group["id"],)).fetchall()
        held = db.execute("""SELECT contract,units FROM inventory
                             WHERE position_id=%s AND units<>0""",(group["id"],)).fetchall()
    if [r["spec"]["contract"]["key"] for r in steps] != contracts:
        raise ValueError("The saved contract list differs from the requested list")
    if len(held) != 1 or (held[0]["contract"],held[0]["units"]) != (contracts[0],units):
        raise ValueError("Held inventory differs from the verified first hedge")
    tape = json.loads(Path(os.environ["DESK_VERIFIED_FEED"]).read_text())
    checked = datetime.now(timezone.utc)
    print("Market snapshot",tape["at"],"spot",tape["symbols"][symbol]["spot"],flush=True)
    results, gross = reviewed_entry_prices(tape,steps,fills,parse_settings(group["settings"]),checked,
                                          units=units,credit_floor=floor)
    print("Gross opening credit if all remaining limits fill",gross)
    for step in results:
        print(step["contract"]["key"],step["units"],step["limit"])
    print("Price check only. No execution request created.")


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("symbol")
    parser.add_argument("--contracts",nargs=4,required=True)
    parser.add_argument("--units",type=int,required=True)
    parser.add_argument("--floor",type=Decimal,required=True)
    args=parser.parse_args()
    try:
        preview(args.symbol,args.contracts,args.units,args.floor)
    except (ValueError, KeyError) as exc:
        # Avoid printing connection errors or any broker-provided identifiers.
        if isinstance(exc,ValueError) and type(exc) is ValueError:
            parser.exit(2,f"Price check blocked: {exc}\n")
        parser.exit(2,"Price check blocked: incomplete market or ledger evidence\n")


if __name__ == "__main__":
    main()
