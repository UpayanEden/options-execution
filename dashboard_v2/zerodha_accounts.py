import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from cryptography.fernet import Fernet
from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, session, url_for
from runner_session import deliver_pending, can_renew_runner, login_problem
from kiteconnect import KiteConnect
from kiteconnect.exceptions import KiteException, TokenException
from requests.exceptions import RequestException

accounts = Blueprint("accounts", __name__, url_prefix="/accounts")
IST = ZoneInfo("Asia/Kolkata")


def init_accounts(app):
    app.config["DESK_DATABASE_URL"] = os.getenv("DESK_DATABASE_URL", "")
    app.config["DESK_JOURNAL_URL"] = os.getenv("DESK_JOURNAL_URL", "")
    if not app.config["DESK_DATABASE_URL"] and not os.getenv("BROKER_DB"):
        raise RuntimeError("Configure DESK_DATABASE_URL or explicitly select a legacy SQLite file with BROKER_DB")
    if app.config["DESK_DATABASE_URL"]:
        # The legacy order-control bridge is always read-only during coexistence.
        app.config["VIEW_ONLY"] = True
    app.config["BROKER_DB"] = os.getenv("BROKER_DB", "/var/lib/strategy-desk/accounts.sqlite3")
    app.config["BROKER_KEY"] = os.getenv("BROKER_KEY", "")
    app.config["DASHBOARD_HOST"] = os.getenv("DASHBOARD_HOST", "localhost")
    app.register_blueprint(accounts)


@contextmanager
def database():
    import pgstore
    if pgstore.enabled():
        with pgstore.transaction() as connection:
            yield connection
        return
    with closing(sqlite3.connect(current_app.config["BROKER_DB"], timeout=8)) as db:
        db.row_factory = sqlite3.Row
        with db:
            db.execute("""CREATE TABLE IF NOT EXISTS accounts (
                owner TEXT NOT NULL, client_id TEXT NOT NULL, credentials BLOB NOT NULL,
                token BLOB, valid_until INTEGER NOT NULL DEFAULT 0,
                state TEXT, browser TEXT, deadline INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(owner, client_id)
            )""")
            db.execute("CREATE TABLE IF NOT EXISTS runner_session_pending (owner TEXT, client_id TEXT, "
                       "PRIMARY KEY(owner,client_id))")
            yield db


def can_view_shared_workspace():
    if current_app.config.get("DESK_DATABASE_URL"):
        return False
    source = current_app.config["SHARED_WORKSPACE_OWNER"]
    viewer = current_app.config["SHARED_WORKSPACE_VIEWER"]
    return bool(current_app.config["VIEW_ONLY"] and viewer and session.get("sub")
                and session.get("email") == viewer
                and source.startswith(f"{session.get('project')}/")
                and source != f"{session.get('project')}/{session['sub']}")


def viewing_shared_workspace():
    return can_view_shared_workspace() and session.get("workspace_scope", "shared") == "shared"


def owner():
    if current_app.config.get("DESK_DATABASE_URL"):
        return "account"
    if viewing_shared_workspace():
        return current_app.config["SHARED_WORKSPACE_OWNER"]
    return f"{session['project']}/{session['sub']}"


def cipher():
    return Fernet(current_app.config["BROKER_KEY"].encode())


def get_account(db, client_id):
    import pgstore
    if isinstance(db, pgstore.Database):
        from flask import g
        g.account_role = pgstore.authorize(db, client_id)
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            pgstore.lock(db, client_id)
    row = db.execute("SELECT * FROM accounts WHERE owner=? AND client_id=?", (owner(), client_id)).fetchone()
    if row is None:
        abort(404)
    return row


class ViewerKite(KiteConnect):
    """Allow the login exchange and the account reads used by the dashboard."""
    def _request(self, route, method, *args, **kwargs):
        login_exchange = method == "POST" and route == "api.token"
        account_read = method == "GET" and route in {
            "orders", "trades", "portfolio.positions", "user.margins", "user.margins.segment"
        }
        if not (login_exchange or account_read):
            raise PermissionError("The V2 broker connection is read-only.")
        return super()._request(route, method, *args, **kwargs)


def kite_client(row):
    key, secret = json.loads(cipher().decrypt(row["credentials"]))
    client_type = ViewerKite if current_app.config["VIEW_ONLY"] else KiteConnect
    return client_type(api_key=key, timeout=8), secret


def back(message):
    flash(message)
    return redirect(url_for("accounts.index"), code=303)


@accounts.before_request
def require_form_token():
    if request.method == "POST" and not secrets.compare_digest(
        request.form.get("csrf", "").encode(), session["logout_token"].encode()
    ):
        abort(403)


@accounts.get("")
def index():
    if current_app.config.get("DESK_DATABASE_URL"):
        from account_access import account_index
        return account_index()
    with database() as db:
        rows = db.execute("SELECT a.client_id,a.valid_until,p.client_id IS NOT NULL AS pending FROM accounts a LEFT JOIN runner_session_pending p USING(owner,client_id) WHERE owner=? ORDER BY a.client_id",
                          (owner(),)).fetchall()
    callback = "https://" + current_app.config["DASHBOARD_HOST"] + url_for("accounts.callback")
    return render_template("accounts.html", accounts=rows, now=time.time(), callback=callback, can_renew_runner=can_renew_runner)


@accounts.post("")
def add():
    client_id = request.form.get("client_id", "").strip().upper()
    key = request.form.get("api_key", "").strip()
    secret = request.form.get("api_secret", "").strip()
    if not re.fullmatch(r"[A-Z0-9]{3,20}", client_id) or not all(0 < len(v) <= 256 for v in (key, secret)):
        return back("Enter your Zerodha client ID, Kite API key and API secret.")
    credentials = cipher().encrypt(json.dumps([key, secret]).encode())
    if current_app.config.get("DESK_DATABASE_URL"):
        from account_access import start_login
        return start_login(client_id, credentials, renewal=False)
    with database() as db:
        added = db.execute("INSERT INTO accounts(owner, client_id, credentials) VALUES (?, ?, ?) "
                           "ON CONFLICT(owner, client_id) DO NOTHING", (owner(), client_id, credentials))
        if not added.rowcount:
            return back(f"{client_id} is already saved.")
    return back(f"{client_id} added. Choose Connect to sign in to Zerodha.")


@accounts.post("/<client_id>/connect")
def connect(client_id):
    if current_app.config.get("DESK_DATABASE_URL"):
        from account_access import start_login
        return start_login(client_id, None, renewal=True)
    state = secrets.token_urlsafe(32)
    with database() as db:
        kite, _ = kite_client(get_account(db, client_id))
        problem = login_problem(client_id, kite.api_key)
        if problem:
            return back(problem)
        db.execute("UPDATE accounts SET state=?, browser=?, deadline=? WHERE owner=? AND client_id=?",
                   (state, session["logout_token"], int(time.time()) + 600, owner(), client_id))
    query = urlencode({"redirect_params": urlencode({"state": state})})
    return redirect(kite.login_url() + "&" + query, code=303)


@accounts.get("/zerodha/callback")
def callback():
    if current_app.config.get("DESK_DATABASE_URL"):
        from account_access import finish_login
        return finish_login()
    state = request.args.get("state", "")
    with database() as db:
        # Consume before contacting Kite so a repeated callback cannot repeat the exchange.
        row = db.execute("""UPDATE accounts SET deadline=0 WHERE owner=? AND state=? AND browser=?
                            AND deadline>? RETURNING *""",
                         (owner(), state, session["logout_token"], int(time.time()))).fetchone()
        if row and viewing_shared_workspace() and not can_renew_runner(row["client_id"]):
            abort(403)
    if not row:
        return back("This Zerodha login has expired or was already used. Choose Connect to try again.")
    client_id = row["client_id"]
    token = request.args.get("request_token")
    if not token or request.args.get("status") == "error":
        return back(f"Login for {client_id} was not completed.")
    kite, secret = kite_client(row)
    problem = login_problem(client_id, kite.api_key)
    if problem:
        return back(problem)
    try:
        result = kite.generate_session(token, api_secret=secret)
    except (KiteException, RequestException):
        return back(f"Zerodha could not complete login for {client_id}. Check the app credentials and reconnect.")
    if result.get("user_id") != client_id or result.get("api_key") != kite.api_key or not result.get("access_token"):
        return back(f"The Zerodha login did not match {client_id} and its Kite app. Switch accounts in Kite and retry.")
    now = datetime.now(IST)
    cutoff = now.replace(hour=6, minute=0, second=0, microsecond=0)
    if cutoff <= now:
        cutoff += timedelta(days=1)
    encrypted_token = cipher().encrypt(result["access_token"].encode())
    with database() as db:
        saved = db.execute("""UPDATE accounts SET token=?, valid_until=?, state=NULL, browser=NULL
                              WHERE owner=? AND client_id=? AND state=?""",
                           (encrypted_token, int(cutoff.timestamp()), owner(), client_id, state))
        if not saved.rowcount:
            return back("A newer account change replaced this login. Return to your accounts to continue.")
        if can_renew_runner(client_id):
            db.execute("INSERT OR IGNORE INTO runner_session_pending VALUES (?,?)", (owner(), client_id))
    if can_renew_runner(client_id):
        return back(deliver_pending(client_id))
    flash(f"{client_id} connected.")
    return redirect(url_for("overview", account=client_id), code=303)


@accounts.post("/<client_id>/retry-session")
def retry_session(client_id):
    if not can_renew_runner(client_id):
        abort(403)
    return back(deliver_pending(client_id))


@accounts.get("/<client_id>/positions")
def positions(client_id):
    with database() as db:
        row = get_account(db, client_id)
    if current_app.config["VIEW_ONLY"]:
        return redirect(url_for("monitor.view", client=client_id, page="positions"))

    if row["valid_until"] <= time.time() or not row["token"]:
        return back(f"Connect {client_id} to view its positions.")
    kite, _ = kite_client(row)
    kite.set_access_token(cipher().decrypt(row["token"]).decode())
    try:
        positions = kite.positions()["net"]
    except TokenException:
        with database() as db:
            db.execute("UPDATE accounts SET valid_until=0, token=NULL WHERE owner=? AND client_id=? AND token=?",
                       (owner(), client_id, row["token"]))
        return back(f"Zerodha has ended the session for {client_id}. Reconnect to view positions.")
    except (KiteException, RequestException):
        return back(f"Zerodha could not load positions for {client_id}. Try again.")
    return render_template("broker_positions.html", client_id=client_id, positions=positions)


@accounts.post("/<client_id>/forget")
def forget(client_id):
    with database() as db:
        db.execute("DELETE FROM accounts WHERE owner=? AND client_id=?", (owner(), client_id))
    return back(f"{client_id} removed from this dashboard.")
