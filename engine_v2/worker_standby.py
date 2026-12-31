"""Observe the configured strategy account without a Kite session or order privileges."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import time

import psycopg

from .core.market_data.bridge import atomic


def observe(dsn):
    with psycopg.connect(dsn, connect_timeout=5) as db:
        db.execute("SET TRANSACTION READ ONLY")
        db.execute("SET LOCAL statement_timeout='5s'")
        if db.execute("SELECT pg_has_role(session_user,'desk_gateway','MEMBER')").fetchone()[0]:
            raise ValueError("Standby requires a separate read-only principal")
        row = db.execute("SELECT * FROM desk_v2.worker_standby()").fetchone()
        if row is None:
            raise ValueError("No account is bound to the standby login")
        mode, instances, enabled, positions = row
        return dict(state="STANDBY", mode=mode, instances=instances, enabled=enabled,
                    open_positions=positions, routing_orders=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--health", action="store_true")
    args = parser.parse_args()
    path = Path("/tmp/desk-worker-health.json")
    if args.health:
        try:
            state = json.loads(path.read_text())
            age = time.time() - state["timestamp"]
            return int(state["state"] != "STANDBY" or not 0 <= age < 30)
        except (OSError, KeyError, ValueError, TypeError):
            return 1
    previous = None
    while True:
        try:
            state = observe(os.environ["DESK_MONITOR_URL"])
        except (psycopg.Error, ValueError, KeyError):
            state = dict(state="ACCOUNT_UNAVAILABLE", routing_orders=False)
        if state != previous:
            print(json.dumps(state), flush=True)
            previous = state
        atomic(path, dict(state, timestamp=datetime.now(timezone.utc).timestamp()))
        time.sleep(5)


if __name__ == "__main__":
    raise SystemExit(main())
