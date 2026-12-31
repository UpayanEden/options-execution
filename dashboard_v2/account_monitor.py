"""Account-scoped monitoring data, kept separate from strategy-level accounting."""

import csv
import io
import json
import time
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal

from flask import (
    redirect,
    url_for,
    Blueprint,
    Response,
    abort,
    render_template,
    request,
    session,
)
from kiteconnect.exceptions import KiteException
from requests.exceptions import RequestException
from zerodha_accounts import IST, cipher, database, get_account, kite_client, owner

monitor = Blueprint("monitor", __name__)
PAGES = {
    "positions": "Positions & margins",
    "orders": "Order book",
    "alerts": "Alerts & activity",
    "reports": "Reports",
}
ORDER_FIELDS = (
    "order_id",
    "tag",
    "exchange",
    "tradingsymbol",
    "transaction_type",
    "quantity",
    "filled_quantity",
    "pending_quantity",
    "average_price",
    "price",
    "product",
    "status",
    "status_message",
    "order_timestamp",
)


def tables(db):
    from pgstore import Database
    if isinstance(db, Database):
        return
    db.execute("""CREATE TABLE IF NOT EXISTS desk_monitor (
               owner TEXT,client TEXT,data TEXT,asof TEXT,problem TEXT,PRIMARY KEY(owner,client))""")
    db.execute("""CREATE TABLE IF NOT EXISTS desk_order (
               owner TEXT,client TEXT,oid TEXT,day TEXT,stamp TEXT,status TEXT,data TEXT,
               PRIMARY KEY(owner,client,oid))""")
    db.execute(
        "CREATE INDEX IF NOT EXISTS desk_order_day ON desk_order(owner,client,day)"
    )


def record_orders(db, key, orders):
    tables(db)
    rows = []
    for order in orders:
        timestamp = order.get("order_timestamp")
        if not timestamp or not order.get("order_id"):
            continue
        detail = {field: order.get(field) for field in ORDER_FIELDS}
        stamp = str(timestamp)
        rows.append(
            (
                *key,
                str(order["order_id"]),
                stamp[:10],
                stamp,
                order.get("status", ""),
                json.dumps(detail, default=str),
            )
        )
    db.executemany(
        """INSERT INTO desk_order VALUES (?,?,?,?,?,?,?) ON CONFLICT(owner,client,oid)
                   DO UPDATE SET status=excluded.status,data=excluded.data,stamp=excluded.stamp""",
        rows,
    )


def refresh_monitor(row):
    if not row["token"] or row["valid_until"] <= time.time():
        return
    key = row["owner"], row["client_id"]
    kite, _ = kite_client(row)
    kite.set_access_token(cipher().decrypt(row["token"]).decode())
    try:
        pos = kite.positions()["net"]
        margins = kite.margins("equity")
        fields = (
            "exchange",
            "tradingsymbol",
            "product",
            "quantity",
            "average_price",
            "last_price",
            "pnl",
            "m2m",
        )
        data = {
            "positions": [{f: p.get(f) for f in fields} for p in pos],
            "margin_net": margins.get("net"),
            "cash": (margins.get("available") or {}).get("cash"),
            "debits": (margins.get("utilised") or {}).get("debits"),
            "span": (margins.get("utilised") or {}).get("span"),
            "exposure": (margins.get("utilised") or {}).get("exposure"),
        }
        reported = [p.get("pnl") for p in pos]
        data["pnl"] = (
            sum(reported)
            if all(isinstance(v, (float, int)) for v in reported)
            else None
        )
        data["open_count"] = sum(1 for p in pos if p.get("quantity"))
        payload = json.dumps(data, allow_nan=False)
        problem = ""
    except (KiteException, RequestException, KeyError, TypeError, ValueError):
        payload = None
        problem = "Kite could not refresh positions and margins."
    with database() as db:
        tables(db)
        from pgstore import lock
        lock(db,key[1])
        current = db.execute(
            "SELECT token FROM accounts WHERE owner=? AND client_id=?", key
        ).fetchone()
        if not current or current[0] != row["token"]:
            return
        db.execute(
            """INSERT INTO desk_monitor VALUES (?,?,?,?,?) ON CONFLICT(owner,client) DO UPDATE SET
                   data=COALESCE(excluded.data,desk_monitor.data),asof=COALESCE(excluded.asof,desk_monitor.asof),
                   problem=excluded.problem""",
            (
                *key,
                payload,
                datetime.now(IST).isoformat(timespec="seconds") if payload else None,
                problem,
            ),
        )


def snapshot(db, key):
    tables(db)
    result = db.execute(
        "SELECT * FROM desk_monitor WHERE owner=? AND client=?", key
    ).fetchone()
    return (
        {
            **json.loads(result["data"] or "{}"),
            "asof": result["asof"],
            "problem": result["problem"],
        }
        if result
        else {}
    )


def range_input(name, default):
    value = request.args.get(name, default)
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        abort(400, "Use an ISO date.")


def csv_report(client, fills):
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(
        (
            "Date and time (IST)",
            "Exchange",
            "Instrument",
            "Side",
            "Quantity",
            "Price",
            "Order ID",
            "Trade ID",
            "Strategy",
            "Position",
        )
    )
    for f in fills:
        values = (
            f["ts"],
            f["exchange"],
            f["instrument"],
            "BUY" if f["qty"] > 0 else "SELL",
            abs(f["qty"]),
            f["price"],
            f["oid"],
            f["tid"],
            f["strategy"],
            f["position"],
        )
        writer.writerow(
            [
                "'" + v
                if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@"))
                else v
                for v in values
            ]
        )
    return Response(
        buffer.getvalue(),
        mimetype="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="{client}-executions.csv"'
        },
    )


@monitor.get("/monitor/<client>/<page>")
def view(client, page):
    from strategy_book import STRATEGIES, fill_rows, initialize

    if page not in PAGES:
        abort(404)
    key = owner(), client
    today = datetime.now(IST).date().isoformat()
    since = range_input("from", today[:8] + "01" if page == "reports" else today)
    until = range_input("to", today)
    if since > until:
        abort(400, "The end date must follow the start date.")
    with database() as db:
        account = get_account(db, client)
        initialize(db)
        data = snapshot(db, key)
        sync = db.execute(
            "SELECT updated,problem FROM desk_sync WHERE owner=? AND client=?", key
        ).fetchone()
        orders = []
        if page in {"orders", "alerts"}:
            query = "SELECT data FROM desk_order WHERE owner=? AND client=? AND day BETWEEN ? AND ?"
            args = [*key, since, until]
            if page == "alerts":
                query += " AND status IN ('REJECTED','CANCELLED')"
            elif request.args.get("status"):
                query += " AND status=?"
                args.append(request.args["status"])
            orders = [
                json.loads(r[0])
                for r in db.execute(query + " ORDER BY stamp DESC,oid DESC", args)
            ]
        reports = {}
        if page == "reports":
            strategy = request.args.get("strategy", session.get("desk_strategy", "all"))
            if strategy != "all" and strategy not in STRATEGIES:
                abort(400)
            session["desk_strategy"] = strategy
            fills = [
                f
                for f in fill_rows(db, key, strategy)
                if since <= f["ts"][:10] <= until
            ]
            if request.args.get("download") == "csv":
                return csv_report(client, fills)
            daily = defaultdict(
                lambda: {
                    "fills": 0,
                    "orders": set(),
                    "buy": Decimal(0),
                    "sell": Decimal(0),
                }
            )
            for f in fills:
                day = daily[f["ts"][:10]]
                day["fills"] += 1
                day["orders"].add(f["oid"])
                day["buy" if f["qty"] > 0 else "sell"] += abs(f["qty"]) * Decimal(
                    f["price"]
                )
            reports = dict(sorted(daily.items(), reverse=True))
    return render_template(
        "monitor.html",
        page=page,
        pages=PAGES,
        client=client,
        portfolio=data,
        sync=sync,
        connected=account["valid_until"] > time.time(),
        orders=orders,
        reports=reports,
        since=since,
        until=until,
        names=STRATEGIES,
    )


@monitor.get("/live-runner")
def live_runner():
    from runner import navigation
    nav = navigation()
    if not nav.get("runner_linked"):
        abort(403)
    return redirect(url_for("runner.panel", client=nav["nav_client"], view="overview"))
