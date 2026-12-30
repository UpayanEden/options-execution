import csv
import io
import json
import math
import re
import secrets
from datetime import datetime
from uuid import uuid4

from account_monitor import PAGES, refresh_monitor, snapshot
from flask import (
    Blueprint,
    abort,
    flash,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from strategy_book import (
    DEFAULTS,
    STRATEGIES,
    build_timelines,
    clean_fill,
    fill_rows,
    save_fills,
    seed,
    sync_account,
)
from zerodha_accounts import IST, database, get_account, owner

desk = Blueprint("desk", __name__)
FIELDS = {
    "put_dist_pct": ("Put distance (%)", 0.01, 100),
    "call_dist_pct": ("Call distance (%)", 0.01, 100),
    "premium_pct": ("Minimum credit / width", 0, 1),
    "lots": ("Lots (0 = auto)", 0, 100000),
    "expiry_type": ("Expiry cycle", None, None),
    "wing_width_pct": ("Target wing distance (% of spot)", 0.01, 100),
    "wing_width_points": ("Fixed wing width (points)", 0.01, 100000),
    "volume_minutes": ("Volume window (min)", 1, 375),
    "volume_multiple": ("Volume multiple", 0.01, 1000),
    "baseline_sessions": ("Baseline sessions", 1, 252),
    "rise_minutes": ("Rise window (min)", 1, 375),
    "step_minutes": ("Step interval (min)", 1, 375),
    "notional": ("Notional (₹)", 1, 1000000000),
}
INTEGER = {
    "lots",
    "volume_minutes",
    "baseline_sessions",
    "rise_minutes",
    "step_minutes",
}


def strategy_value(value, allow_all=False):
    if value not in STRATEGIES and not (allow_all and value == "all"):
        abort(400)
    return value


def open_scope(db, client_id):
    key = owner(), client_id
    get_account(db, client_id)
    seed(db, key)
    return key


def workspace_url(client, strategy, section=None):
    return url_for("overview", account=client, strategy=strategy, _anchor=section)


@desk.before_request
def protect_changes():
    if request.endpoint == "desk.import_history":
        request.max_content_length = 2_100_000
    if request.method == "POST" and not secrets.compare_digest(
        request.form.get("csrf", "").encode(), session["logout_token"].encode()
    ):
        abort(403)


def workspace():
    with database() as db:
        accounts = db.execute(
            "SELECT client_id FROM accounts WHERE owner=? ORDER BY valid_until DESC,client_id",
            (owner(),),
        ).fetchall()
        if not accounts:
            return render_template("overview.html", accounts=[])
        known = {row["client_id"] for row in accounts}
        saved = session.get("desk_account")
        client = request.args.get("account") or (saved if saved in known else accounts[0]["client_id"])
        from runner import runner_account
        default = "condor" if runner_account(client) else "all"
        strategy = strategy_value(request.args.get("strategy", session.get("desk_strategy", default)), True)
        key = open_scope(db, client)
        session.update(desk_account=client, desk_strategy=strategy)
        linked = runner_account(client) and bool(get_account(db, client)["token"])
        portfolio = snapshot(db, key)
        fills = fill_rows(db, key, strategy)
        totals = dict(
            db.execute(
                "SELECT strategy,count(*) FROM strategy_stock WHERE owner=? AND client=? "
                "AND enabled=1 GROUP BY strategy",
                key,
            ).fetchall()
        )
        sync = db.execute(
            "SELECT updated,problem FROM desk_sync WHERE owner=? AND client=?", key
        ).fetchone()
        groups = db.execute(
            """SELECT DISTINCT strategy,position,underlying FROM desk_assignment
                               WHERE owner=? AND client=? AND manual=1 ORDER BY underlying,position""",
            key,
        ).fetchall()
        stocks = []
        if strategy != "all":
            stocks = db.execute(
                "SELECT * FROM strategy_stock WHERE owner=? AND client=? AND strategy=? "
                "ORDER BY symbol",
                (*key, strategy),
            ).fetchall()
    timelines = build_timelines(fills)
    # Compute a shared time axis for the position bars and their actual fills.
    now = datetime.now(IST)
    for t in timelines:
        t["begin"] = datetime.fromisoformat(t["first"]).timestamp()
        t["end"] = datetime.fromisoformat(t["last"]).timestamp()
        if not t["flat"] and not t["order_group"]:
            t["end"] = max(t["end"], now.timestamp())
    start = min((t["begin"] for t in timelines), default=now.timestamp())
    end = max((t["end"] for t in timelines), default=now.timestamp())
    span = max(end - start, 1)
    for t in timelines:
        t["left"] = 100 * (t["begin"] - start) / span
        t["width"] = 100 * (t["end"] - t["begin"]) / span
        for f in t["events"]:
            f["x"] = 100 * (datetime.fromisoformat(f["ts"]).timestamp() - start) / span
    page = max(1, request.args.get("page", 1, type=int))
    pages = max(1, (len(timelines) + 19) // 20)
    page = min(page, pages)
    order_map = {f["oid"]: f for f in fills}
    model = dict(
        accounts=accounts,
        client=client,
        strategy=strategy,
        names=STRATEGIES,
        totals=totals,
        stocks=stocks,
        groups=groups,
        portfolio=portfolio,
        timelines=timelines[(page - 1) * 20 : page * 20],
        pages=pages,
        page=page,
        axis=[
            datetime.fromtimestamp(v, IST).strftime("%d %b %Y · %H:%M")
            for v in (start, end)
        ],
        fills=len(fills),
        orders=len(order_map),
        positions=len(timelines),
        sync=sync,
        unassigned=sum(x["strategy"] == "unassigned" for x in order_map.values()),
        enabled=sum(totals.values()) if strategy == "all" else totals.get(strategy, 0),
    )


    if linked and strategy == "condor":
        from runner import EngineUnavailable, render_module
        try:
            return render_module(client, "overview", workspace=model)
        except EngineUnavailable as exc:
            model["runner_problem"] = str(exc)
    return render_template("overview.html", **model)


@desk.post("/strategies/<client>/refresh")
def refresh(client):
    strategy = strategy_value(request.form.get("strategy", "all"), True)
    with database() as db:
        row = get_account(db, client)
    problem = sync_account(row)
    refresh_monitor(row)
    flash(problem or "Kite trade book refreshed.")
    page = request.form.get("monitor_page")
    if page in PAGES:
        return redirect(url_for("monitor.view", client=client, page=page), 303)
    return redirect(workspace_url(client, strategy), 303)


@desk.route("/strategies/<client>/<strategy>/stock", methods=["GET", "POST"])
def stock(client, strategy):
    strategy_value(strategy)
    symbol = request.args.get("symbol", "").upper()
    with database() as db:
        key = open_scope(db, client)
        from runner import runner_account
        if strategy == "condor" and runner_account(client) and get_account(db,client)["token"]:
            flash("Use the live order sheet to edit Iron Condor contract parameters.")
            return redirect(url_for("runner.panel", client=client, view="sheet"), 303)
        row = db.execute(
            "SELECT * FROM strategy_stock WHERE owner=? AND client=? AND strategy=? AND symbol=?",
            (*key, strategy, symbol),
        ).fetchone()
        if symbol and not row:
            abort(404)
        params = json.loads(row["params"]) if row else DEFAULTS[strategy].copy()
        if request.method == "POST":
            new_symbol = symbol or request.form.get("symbol", "").strip().upper()
            try:
                if not re.fullmatch(r"[A-Z0-9][A-Z0-9&.\-]{0,39}", new_symbol):
                    raise ValueError("Enter a valid exchange symbol.")
                for field in DEFAULTS[strategy]:
                    raw = request.form.get(field, "").strip()
                    if field == "expiry_type":
                        if raw not in {"monthly", "weekly"}:
                            raise ValueError("Select an expiry cycle.")
                        params[field] = raw
                    elif field == "wing_width_points" and not raw:
                        params[field] = None
                    else:
                        label, minimum, maximum = FIELDS[field]
                        try:
                            number = int(raw) if field in INTEGER else float(raw)
                        except ValueError:
                            raise ValueError(
                                f"Enter a valid number for {label}."
                            ) from None
                        if (
                            not math.isfinite(number)
                            or not minimum <= number <= maximum
                        ):
                            raise ValueError(
                                f"{label} must be between {minimum} and {maximum}."
                            )
                        params[field] = number
                if (
                    strategy == "momentum"
                    and params["step_minutes"] > params["rise_minutes"]
                ):
                    raise ValueError("Step interval must fit inside the rise window.")
            except ValueError as exc:
                flash(str(exc))
            else:
                values = (int("enabled" in request.form), json.dumps(params))
                if row:
                    saved = db.execute(
                        "UPDATE strategy_stock SET enabled=?,params=?,version=version+1 WHERE "
                        "owner=? AND client=? AND strategy=? AND symbol=? AND version=?",
                        (
                            *values,
                            *key,
                            strategy,
                            symbol,
                            request.form.get("version", ""),
                        ),
                    )
                else:
                    saved = db.execute(
                        "INSERT INTO strategy_stock VALUES (?,?,?,?,?,?,1) ON CONFLICT DO NOTHING",
                        (*key, strategy, new_symbol, *values),
                    )
                flash(
                    f"{new_symbol} saved."
                    if saved.rowcount
                    else "Settings changed or this symbol already exists. Reopen its settings."
                )
                return redirect(workspace_url(client, strategy, "stocks"), 303)
        return render_template(
            "stock.html",
            client=client,
            strategy=strategy,
            name=STRATEGIES[strategy],
            symbol=symbol,
            row=row,
            params=params,
            fields=FIELDS,
            integer=INTEGER,
        )


@desk.post("/strategies/<client>/assign")
def assign(client):
    strategy = strategy_value(request.form.get("strategy"))
    orders = list(dict.fromkeys(request.form.getlist("order")))
    if not orders or len(orders) > 500:
        flash("Select at least one filled order on this page.")
        return redirect(workspace_url(client, "all", "timelines"), 303)
    with database() as db:
        key = open_scope(db, client)
        marks = ",".join("?" for _ in orders)
        count = db.execute(
            f"SELECT COUNT(DISTINCT oid) FROM desk_fill WHERE owner=? AND client=? AND oid IN ({marks})",
            (*key, *orders),
        ).fetchone()[0]
        if count != len(orders):
            abort(400)
        position = request.form.get("position", "")
        symbol = request.form.get("symbol", "").strip().upper()
        if position:
            group = db.execute(
                "SELECT underlying FROM desk_assignment WHERE owner=? AND client=? AND strategy=? "
                "AND position=? AND manual=1 LIMIT 1",
                (*key, strategy, position),
            ).fetchone()
            if not group:
                flash("Choose a position belonging to the selected strategy.")
                return redirect(workspace_url(client, "all", "timelines"), 303)
            symbol = group[0]
        else:
            if not re.fullmatch(r"[A-Z0-9][A-Z0-9&.\-]{0,39}", symbol):
                flash("Enter the underlying stock symbol for the new position.")
                return redirect(workspace_url(client, "all", "timelines"), 303)
            position = uuid4().hex
        db.executemany(
            "INSERT INTO desk_assignment VALUES (?,?,?,?,?,?,1) ON CONFLICT(owner,client,oid) DO UPDATE SET strategy=excluded.strategy,position=excluded.position,underlying=excluded.underlying,manual=1",
            [(*key, order, strategy, position, symbol) for order in orders],
        )
    flash(f"{len(orders)} filled order(s) linked to {symbol}.")
    return redirect(workspace_url(client, strategy, "timelines"), 303)


@desk.get("/strategies/<client>/<strategy>/position/<position>")
def detail(client, strategy, position):
    if strategy != "unassigned":
        strategy_value(strategy)
    with database() as db:
        key = open_scope(db, client)
        events = [
            f
            for f in fill_rows(db, key, "all" if strategy == "unassigned" else strategy)
            if f["position"] == position and f["strategy"] == strategy
        ]
    if not events:
        abort(404)
    t = build_timelines(events)[0]
    return render_template(
        "timeline.html",
        t=t,
        client=client,
        names=STRATEGIES,
        instruments=sorted({e["instrument"] for e in events}),
    )


@desk.post("/strategies/<client>/import")
def import_history(client):
    file = request.files.get("tradebook")
    if not file:
        abort(400)
    with database() as db:
        key = open_scope(db, client)
        try:
            text = file.read(2_000_001)
            if len(text) > 2_000_000:
                raise ValueError("Use a CSV smaller than 2 MB.")
            reader = csv.reader(io.StringIO(text.decode("utf-8-sig")))
            required = {
                "symbol",
                "exchange",
                "trade_type",
                "quantity",
                "price",
                "trade_id",
                "order_id",
                "order_execution_time",
            }
            header = None
            for line in reader:
                names = [s.strip().lower().replace(" ", "_") for s in line]
                if required.issubset(names):
                    header = names
                    break
                if (
                    len(names) > 1
                    and names[0].rstrip(":") in {"client_id", "client_code"}
                    and names[1]
                    and names[1].upper() != client
                ):
                    raise ValueError("This tradebook belongs to another account.")
            if not header:
                raise ValueError(
                    "Select a Zerodha Console tradebook CSV with order execution times and trade IDs."
                )
            fills = []
            for line in reader:
                if not any(s.strip() for s in line):
                    continue
                record = dict(zip(header, [s.strip() for s in line]))
                if record.get("client_id", client).upper() != client:
                    raise ValueError("This tradebook belongs to another account.")
                fills.append(
                    clean_fill(
                        {
                            "exchange": record["exchange"],
                            "order_id": record["order_id"],
                            "trade_id": record["trade_id"],
                            "tradingsymbol": record["symbol"],
                            "fill_timestamp": record["order_execution_time"],
                            "quantity": record["quantity"],
                            "average_price": record["price"],
                            "transaction_type": record["trade_type"].upper(),
                        }
                    )
                )
            if not fills:
                raise ValueError("The file contains no executions.")
            db.execute("SAVEPOINT import_fills")
            try:
                save_fills(db, key, fills, {})
            except ValueError:
                db.execute("ROLLBACK TO import_fills")
                raise
            db.execute("RELEASE import_fills")
        except (ValueError, ArithmeticError, KeyError, csv.Error) as exc:
            flash(f"Import stopped. {exc}")
        else:
            flash(
                f"Processed {len(fills)} tradebook fills for {client}. Duplicate fills are counted once."
            )
    return redirect(workspace_url(client, "all", "timelines"), 303)


def stock_selection_rows(db, key):
    import hashlib
    rows = db.execute("SELECT strategy,symbol,enabled,version FROM strategy_stock "
                      "WHERE owner=? AND client=? ORDER BY symbol,strategy", key).fetchall()
    revision = hashlib.sha256(json.dumps([tuple(r) for r in rows]).encode()).hexdigest()
    return rows, revision


@desk.post("/stocks/<client>/workspace-toggle")
def toggle_workspace_stock(client):
    strategy = strategy_value(request.form.get("strategy"))
    symbol = request.form.get("symbol", "")
    state = request.form.get("state")
    revision = request.form.get("version", "")
    if (not re.fullmatch(r"[A-Z0-9][A-Z0-9&._-]{0,39}", symbol)
            or state not in {"enabled", "disabled"} or not re.fullmatch(r"[0-9]{1,16}", revision)):
        abort(400)
    desired = state == "enabled"
    with database() as db:
        # Seeding acquires the SQLite write transaction before the version check.
        key = (*open_scope(db, client), strategy, symbol)
        where = "owner=? AND client=? AND strategy=? AND symbol=?"
        row = db.execute(f"SELECT enabled,version FROM strategy_stock WHERE {where}", key).fetchone()
        enabled, version = (bool(row["enabled"]), row["version"]) if row else (False, 0)
        status = 200
        if desired != enabled:
            if int(revision) != version:
                status = 409
            else:
                if row:
                    db.execute(f"UPDATE strategy_stock SET enabled=?,version=version+1 WHERE {where}",
                               (int(desired), *key))
                else:
                    db.execute("INSERT INTO strategy_stock(owner,client,strategy,symbol,enabled,params,version) "
                               "VALUES(?,?,?,?,?,?,1)", (*key, int(desired), json.dumps(DEFAULTS[strategy])))
                enabled, version = desired, version + 1
        count = db.execute("SELECT count(*) FROM strategy_stock WHERE owner=? AND client=? "
                           "AND strategy=? AND enabled=1", key[:3]).fetchone()[0]
    message = ("Selection changed in another tab. Review and try again." if status == 409
               else f"{symbol} {'enabled' if enabled else 'disabled'} in V2.")
    if request.accept_mimetypes.best == "application/json":
        return dict(enabled=enabled, version=version, count=count, message=message), status
    flash(message)
    return redirect(url_for("desk.selections", client=client), 303)


@desk.route("/stocks/<client>", methods=["GET", "POST"])
def selections(client):
    from runner import EngineUnavailable, engine_request, error_text, read_model, runner_account
    with database() as db:
        key = open_scope(db, client)
        linked = runner_account(client) and bool(get_account(db, client)["token"])
        rows, version = stock_selection_rows(db, key)
    live = None
    problem = ""
    if linked:
        try:
            live = read_model("desk/stocks")
        except EngineUnavailable as exc:
            problem = str(exc)
    if request.method == "POST":
        strategy = strategy_value(request.form.get("strategy"))
        symbol = request.form.get("symbol", "").upper().strip()
        state = request.form.get("state", "")
        if not re.fullmatch(r"[A-Z0-9][A-Z0-9&._-]{0,39}",symbol) or state not in ("enabled","disabled"):
            abort(400)
        enabled = state == "enabled"
        if linked and strategy == "condor":
            if live is None:
                flash(problem)
            elif request.form.get("live_revision") != live["revision"]:
                flash("Live settings changed. Review the table and save again.")
            else:
                expiry = request.form.get("expiry", "").strip()
                candidates = [r for r in live["stocks"] if r["symbol"]==symbol]
                row = next((r for r in candidates if r["expiry_date"] == expiry),None)
                if candidates and row is None:
                    flash("Select the existing expiry shown in the table. Use the order sheet to add another expiry.")
                elif row is None and (not enabled or request.form.get("add_live")!="yes"):
                    flash("To enable a new live stock, confirm its initial settings below.")
                else:
                    defaults = {k:v for k,v in DEFAULTS["condor"].items() if k!="wing_width_points"}
                    fields = {k:(row[k] if row and row.get(k) is not None else v) for k,v in defaults.items()}
                    fields.update(enabled=enabled,expiry_date=expiry or None)
                    payload = {"symbol":symbol,"fields":fields,"revision":live["revision"],"original_expiry":expiry or None}
                    action = "config" if row else "add-stock"
                    try:
                        status, _, body = engine_request("order-sheet/"+action, method="POST",
                            body=json.dumps(payload).encode(),headers={"Content-Type":"application/json",
                            "X-Order-Sheet-Key":request.form.get("operator_key","")})
                        flash(f"{symbol} {state} for live Iron Condor." if status==200 else error_text(body))
                    except EngineUnavailable:
                        flash("The control connection was interrupted. Check the live setting before retrying.")
        else:
            with database() as db:
                key = open_scope(db,client)
                _, current = stock_selection_rows(db,key)
                if current != request.form.get("version"):
                    flash("Stock selections changed. Review the table and save again.")
                else:
                    db.execute("INSERT INTO strategy_stock(owner,client,strategy,symbol,enabled,params,version) "
                               "VALUES(?,?,?,?,?,?,1) ON CONFLICT(owner,client,strategy,symbol) DO UPDATE SET "
                               "enabled=excluded.enabled,version=strategy_stock.version+1",
                               (*key,strategy,symbol,int(enabled),json.dumps(DEFAULTS[strategy])))
                    flash(f"{symbol} {state} for {STRATEGIES[strategy]}.")
        return redirect(url_for("desk.selections",client=client,symbol=symbol,choice=strategy),303)
    matrix = {}
    for row in rows:
        entry = matrix.setdefault(row["symbol"], {})
        entry[row["strategy"]] = bool(row["enabled"])
        entry.setdefault("versions", {})[row["strategy"]] = row["version"]
    for row in (live or {}).get("stocks",[]):
        matrix.setdefault(row["symbol"],{}).setdefault("expiries",[]).append(
            (row["expiry_date"],row["enabled"] is not False))
    selected = request.args.get("choice", session.get("desk_strategy"))
    selected = selected if selected in STRATEGIES else "condor"
    symbol = request.args.get("symbol", "")
    stock = matrix.get(symbol, {})
    selected_on = (dict(stock.get("expiries", [])).get(request.args.get("expiry", ""), False)
                   if linked and selected == "condor" else stock.get(selected, False))
    return render_template("selections.html",client=client,names=STRATEGIES,linked=linked,
                           matrix=sorted(matrix.items()),version=version,live=live,problem=problem,
                           symbol=symbol, choice=selected, selected_on=selected_on)
