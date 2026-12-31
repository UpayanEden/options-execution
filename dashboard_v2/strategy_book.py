"""Account-scoped strategy settings and a read-only broker execution journal."""

import json
import logging
import re
import time
from collections import Counter, defaultdict
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from account_monitor import record_orders, refresh_monitor
from flask import current_app
from kiteconnect.exceptions import KiteException, TokenException
from requests.exceptions import RequestException
from zerodha_accounts import IST, cipher, database, kite_client

log = logging.getLogger(__name__)

STRATEGIES = {"condor": "Iron Condor", "momentum": "Cash Momentum", "butterfly": "Iron Butterfly"}
UNIVERSE = json.loads(
    (Path(__file__).parent / "strategy_data/universe.json").read_text()
)
DEFAULTS = {
    "condor": {
        "put_dist_pct": 5,
        "call_dist_pct": 5,
        "premium_pct": 0.4,
        "lots": 0,
        "expiry_type": "monthly",
        "wing_width_points": None,
    },
    "butterfly": {"wing_width_pct": 2, "lots": 1, "expiry_type": "monthly"},
    "momentum": {
        "volume_minutes": 15,
        "volume_multiple": 2,
        "baseline_sessions": 20,
        "rise_minutes": 10,
        "step_minutes": 2,
        "notional": 100000,
    },
}
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS strategy_stock (
       owner TEXT, client TEXT, strategy TEXT, symbol TEXT, enabled INTEGER, params TEXT, version INTEGER DEFAULT 1,
       PRIMARY KEY(owner,client,strategy,symbol))""",
    """CREATE TABLE IF NOT EXISTS strategy_seed (
       owner TEXT, client TEXT, PRIMARY KEY(owner,client))""",
    """CREATE TABLE IF NOT EXISTS strategy_universe_seed (
       owner TEXT, client TEXT, strategy TEXT, PRIMARY KEY(owner,client,strategy))""",
    """CREATE TABLE IF NOT EXISTS desk_fill (
       owner TEXT, client TEXT, exchange TEXT, oid TEXT, tid TEXT, instrument TEXT, ts TEXT,
       qty INTEGER, price TEXT, PRIMARY KEY(owner,client,exchange,oid,tid))""",
    """CREATE TABLE IF NOT EXISTS desk_assignment (
       owner TEXT, client TEXT, oid TEXT, strategy TEXT, position TEXT, underlying TEXT, manual INTEGER,
       PRIMARY KEY(owner,client,oid))""",
    """CREATE TABLE IF NOT EXISTS desk_sync (
       owner TEXT, client TEXT, updated TEXT, problem TEXT, PRIMARY KEY(owner,client))""",
)


def initialize(db):
    from pgstore import Database
    if isinstance(db, Database):
        return
    for command in SCHEMA:
        db.execute(command)


def seed(db, key):
    initialize(db)
    from pgstore import Database, authorize
    if isinstance(db, Database) and authorize(db,key[1]) != "full":
        return
    first_seed = db.execute("INSERT INTO strategy_seed VALUES (?,?) ON CONFLICT DO NOTHING", key).rowcount
    for strategy, entries in UNIVERSE.items():
        if not db.execute("INSERT INTO strategy_universe_seed VALUES (?,?,?) ON CONFLICT DO NOTHING",
                          (*key, strategy)).rowcount:
            continue
        # Older workspaces already seeded these two together, including any later user edits.
        if not first_seed and strategy in {"condor", "momentum"}:
            continue
        for item in entries:
            row = item if isinstance(item, dict) else {"symbol": item}
            params = {k: row.get(k, v) for k, v in DEFAULTS[strategy].items()}
            db.execute(
                "INSERT INTO strategy_stock VALUES (?,?,?,?,?,?,1) ON CONFLICT DO NOTHING",
                (
                    *key,
                    strategy,
                    row["symbol"],
                    int(row.get("enabled", True) and not (isinstance(db, Database) and strategy == "momentum")),
                    json.dumps(params),
                ),
            )


def stamp(value):
    if not value or len(str(value)) <= 10:
        raise ValueError("A fill requires its execution time.")
    value = datetime.fromisoformat(str(value))
    return (
        (value if value.tzinfo else value.replace(tzinfo=IST))
        .astimezone(IST)
        .isoformat(timespec="seconds")
    )


def clean_fill(row):
    # Kite's fill_timestamp is the trade time. Order creation may precede execution.
    ts = stamp(row.get("fill_timestamp") or row.get("exchange_timestamp"))
    text = [
        str(row.get(k) or "").strip()
        for k in ("exchange", "order_id", "trade_id", "tradingsymbol")
    ]
    price = Decimal(str(row["average_price"]))
    qty = int(row["quantity"])
    side = row["transaction_type"]
    if (
        not all(text)
        or not price.is_finite()
        or price <= 0
        or qty <= 0
        or side not in ("BUY", "SELL")
    ):
        raise ValueError(
            "A trade is missing its broker identifiers, side, quantity or price."
        )
    return (*text, ts, qty if side == "BUY" else -qty, format(price.normalize(), "f"))


def save_fills(db, key, fills, orders):
    for exchange, oid, tid, contract, ts, qty, price in fills:
        existing = db.execute(
            "SELECT instrument,ts,qty,price FROM desk_fill WHERE owner=? AND client=? "
            "AND exchange=? AND oid=? AND tid=?",
            (*key, exchange, oid, tid),
        ).fetchone()
        if existing:
            if tuple(existing) != (contract, ts, qty, price):
                raise ValueError(
                    "An existing trade ID has conflicting execution details."
                )
        else:
            db.execute(
                "INSERT INTO desk_fill VALUES (?,?,?,?,?,?,?,?,?)",
                (*key, exchange, oid, tid, contract, ts, qty, price),
            )
        order = orders.get(oid, {})
        tag = order.get("tag") or ""
        if exchange == "NFO" and re.fullmatch(
            r"(?:lci[0-9a-f]{17}|px85[0-9a-f]{16})", tag
        ):
            # A runner tag identifies the strategy. Only a confirmed position assignment joins orders.
            db.execute(
                "INSERT INTO desk_assignment VALUES (?,?,?,?,?,?,0) ON CONFLICT DO NOTHING",
                (*key, oid, "condor", "order:" + oid, contract),
            )


def sync_account(row):
    key = row["owner"], row["client_id"]
    problem = ""
    try:
        if row["valid_until"] <= time.time() or not row["token"]:
            return "Reconnect this account to refresh fills."
        kite, _ = kite_client(row)
        kite.set_access_token(cipher().decrypt(row["token"]).decode())
        orders = {str(o["order_id"]): o for o in kite.orders()}
        fills = [clean_fill(t) for t in kite.trades()]
        with database() as db:
            initialize(db)
            # Serialize with disconnect/reconnect and discard superseded responses.
            from pgstore import lock
            lock(db,key[1])
            current = db.execute(
                "SELECT token FROM accounts WHERE owner=? AND client_id=?", key
            ).fetchone()
            if not current or current[0] != row["token"]:
                return "Account connection changed. Refresh again."
            save_fills(db, key, fills, orders)
            record_orders(db, key, orders.values())
            db.execute(
                "INSERT INTO desk_sync VALUES (?,?,?,?) ON CONFLICT(owner,client) DO UPDATE SET updated=excluded.updated,problem=excluded.problem",
                (*key, datetime.now(IST).isoformat(timespec="seconds"), ""),
            )
        return ""
    except TokenException:
        problem = "Kite session expired. Reconnect this account."
    except (KiteException, RequestException):
        problem = (
            "Kite could not supply the trade book. Saved fills are still available."
        )
    except (ValueError, ArithmeticError, KeyError, TypeError):
        problem = "The broker returned incomplete or conflicting trade details. The previous journal is retained."
    with database() as db:
        initialize(db)
        if not db.execute(
            "SELECT 1 FROM accounts WHERE owner=? AND client_id=? AND token=?",
            (*key, row["token"]),
        ).fetchone():
            return problem
        if problem.startswith("Kite session expired"):
            db.execute(
                "UPDATE accounts SET valid_until=0,token=CASE WHEN ? THEN token ELSE NULL END "
                "WHERE owner=? AND client_id=? AND token=?",
                (current_app.config["VIEW_ONLY"], *key, row["token"]),
            )
        db.execute(
            "INSERT INTO desk_sync VALUES (?,?,NULL,?) ON CONFLICT(owner,client) "
            "DO UPDATE SET problem=excluded.problem",
            (*key, problem),
        )
    return problem


def fill_rows(db, key, strategy):
    query = """SELECT f.exchange,f.oid,f.tid,f.instrument,f.ts,f.qty,f.price,
                      COALESCE(a.strategy,'unassigned') AS strategy,
                      COALESCE(a.position,'order:' || f.oid) AS position,
                      COALESCE(a.underlying,f.instrument) AS underlying
               FROM desk_fill f LEFT JOIN desk_assignment a USING(owner,client,oid)
               WHERE f.owner=? AND f.client=?"""
    args = list(key)
    if strategy != "all":
        query += " AND a.strategy=?"
        args.append(strategy)
    return [dict(r) for r in db.execute(query + " ORDER BY f.ts,f.oid,f.tid", args)]


def build_timelines(fills):
    groups = defaultdict(list)
    for fill in fills:
        groups[fill["strategy"], fill["position"]].append(fill)
    items = []
    for (strategy, position), series in groups.items():
        inventory = Counter()
        cash = Decimal(0)
        for fill in series:
            inventory[fill["exchange"], fill["instrument"]] += fill["qty"]
            cash -= fill["qty"] * Decimal(fill["price"])
        items.append(
            {
                "strategy": strategy,
                "position": position,
                "symbol": series[0]["underlying"],
                "first": series[0]["ts"],
                "last": series[-1]["ts"],
                "events": series,
                "cash": cash,
                "flat": not any(inventory.values()),
                "order_group": position.startswith("order:"),
                "orders": len({f["oid"] for f in series}),
            }
        )
    return sorted(items, key=lambda item: item["last"], reverse=True)


def collect():
    from app import create_app

    app = create_app()
    with app.app_context():
        while True:
            try:
                with database() as db:
                    rows = db.execute(
                        "SELECT * FROM accounts WHERE valid_until>? AND token IS NOT NULL",
                        (int(time.time()),),
                    ).fetchall()
                for row in rows:
                    sync_account(row)
                    refresh_monitor(row)
            except Exception:
                log.exception("Strategy journal refresh interrupted")
            # Account-mode admission requires positions and orders sampled within 60 seconds.
            time.sleep(20 if app.config.get("DESK_DATABASE_URL") else 180)


if __name__ == "__main__":
    collect()
