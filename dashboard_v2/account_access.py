"""Membership, invitations and verified login for the account-based desk."""
from datetime import datetime, timedelta
import secrets
import time
from urllib.parse import urlencode

from flask import Blueprint, abort, current_app, flash, g, redirect, render_template, request, session, url_for
from kiteconnect.exceptions import KiteException
from requests.exceptions import RequestException

import pgstore
from runner_session import can_renew_runner, deliver_pending, v1_retired
from zerodha_accounts import back, cipher, database, IST, kite_client

people = Blueprint("people", __name__)


def protect_account_request():
    endpoint = request.endpoint
    if endpoint in {"switch_workspace","accounts.forget"} and not request.view_args:
        abort(404)
    args = request.view_args or {}
    client = args.get("client") or args.get("client_id") or request.args.get("account")
    write = request.method not in {"GET","HEAD","OPTIONS"}
    if client and endpoint != "people.accept":
        with database() as db:
            g.account_role = pgstore.authorize(db, client, write)
    if endpoint == "accounts.forget" or (write and endpoint in {"runner.panel","runner.data"}):
        abort(403)
    if write and endpoint not in {"google_login","logout"}:
        received = request.form.get("csrf") or request.headers.get("X-CSRF-Token","")
        if not secrets.compare_digest(received.encode(),session["logout_token"].encode()):
            abort(403)


def account_index():
    with database() as db:
        rows = db.execute("""SELECT client_id,valid_until,renewed_by,renewed_at,member_role(client_id) AS role,
            EXISTS(SELECT 1 FROM runner_session_pending p WHERE p.client_id=a.client_id) AND NOT EXISTS(SELECT FROM mode_settings s WHERE s.client_id=a.client_id AND s.v1_fenced IS NOT NULL) AS pending
            FROM accounts a ORDER BY client_id""").fetchall()
        incoming = db.execute("""SELECT client_id,role FROM invitations WHERE email=current_setting('desk.email')
                    AND accepted_by IS NULL AND expires>now() ORDER BY expires""").fetchall()
    return render_template("accounts.html",accounts=rows,invites=incoming,now=time.time(),
                           callback="https://"+current_app.config["DASHBOARD_HOST"]+url_for("accounts.callback"),
                           can_renew_runner=can_renew_runner)


@people.get("/accounts/<client>/people")
def members(client):
    with database() as db:
        rows = db.execute("SELECT subject,role,joined_at FROM memberships WHERE client_id=? ORDER BY joined_at",(client,)).fetchall()
    return render_template("people.html",client=client,people=rows,can_invite=g.account_role=="full")


@people.post("/accounts/<client>/people/invite")
def invite(client):
    email = request.form.get("email","").strip().lower()
    role = request.form.get("role")
    if email not in current_app.config["DESK_ALLOWED_EMAILS"] or role not in ("full","read"):
        abort(400)
    with database() as db:
        db.execute("SELECT invite_member(?,?,?)",(client,email,role))
    flash("Invitation saved. The recipient can accept it after Google sign-in.")
    return redirect(url_for("people.members",client=client),303)


@people.post("/accounts/<client>/people/accept")
def accept(client):
    with database() as db:
        if not db.execute("SELECT accept_invitation(?)",(client,)).fetchone()[0]:
            abort(404)
    return redirect(url_for("overview",account=client),303)


def start_login(client, credentials, renewal):
    generation = None
    with database() as db:
        if not renewal:
            role = db.execute("SELECT member_role(?)", (client,)).fetchone()[0]
            if role == "read":
                abort(403)
            if role == "full":
                return redirect(url_for("accounts.index"),303)
        if renewal:
            pgstore.authorize(db,client,True)
            account = db.execute("SELECT * FROM accounts WHERE client_id=?",(client,)).fetchone()
            if account["valid_until"]>time.time() and request.form.get("confirm_generation") != str(account["generation"]):
                return render_template("confirm_renewal.html",account=account)
            credentials = account["credentials"]
            generation = account["generation"]
        kite,_ = kite_client({"credentials":credentials})
        state = secrets.token_urlsafe(32)
        db.execute("""INSERT INTO login_attempts(proof,subject,browser,client_id,credentials,deadline,generation,renewal)
            VALUES (?,current_setting('desk.subject'),current_setting('desk.browser'),?,?,now()+interval '10 minutes',?,?)""",
                   (pgstore.digest(state),client,credentials,generation,renewal))
    return redirect(kite.login_url()+"&"+urlencode({"redirect_params":urlencode({"state":state})}),303)


def finish_login():
    proof = pgstore.digest(request.args.get("state",""))
    with database() as db:
        attempt = db.execute("""UPDATE login_attempts SET consumed=true
           WHERE proof=? AND NOT consumed AND deadline>now() RETURNING *""",(proof,)).fetchone()
    if not attempt:
        return back("This sign-in has expired or was already used.")
    client = attempt["client_id"]
    ticket = request.args.get("request_token")
    if not ticket or request.args.get("status") == "error":
        return back("Kite sign-in was not completed.")
    kite, secret = kite_client(attempt)
    with database() as db:
        pgstore.lock(db,client)
        if not db.execute("SELECT login_is_current(?)",(proof,)).fetchone()[0]:
            return back("A newer session or permission change superseded this sign-in.")
        try:
            identity = kite.generate_session(ticket,api_secret=secret)
        except (KiteException, RequestException):
            return back("Kite could not complete sign-in.")
        if identity.get("user_id") != client or identity.get("api_key") != kite.api_key or not identity.get("access_token"):
            return back("Kite returned a different account or app.")
        # Prevent a different app session from replacing the one V1 consumes.
        expected = current_app.config["RUNNER_KITE_KEY_HASH"]
        runner_client = pgstore.digest(client) == current_app.config["RUNNER_CLIENT_HASH"]
        if runner_client and expected and not secrets.compare_digest(pgstore.digest(kite.api_key),expected):
            return back("The selected Kite app does not match the linked runner.")
        now = datetime.now(IST)
        cutoff = now.replace(hour=6,minute=0,second=0,microsecond=0)
        if cutoff <= now:
            cutoff += timedelta(days=1)
        sealed = cipher().encrypt(identity["access_token"].encode())
        if not db.execute("SELECT publish_login(?,?,?,?)",(proof,sealed,int(cutoff.timestamp()),pgstore.digest(kite.api_key))).fetchone()[0]:
            return back("The sign-in expired or another account change superseded it.")
        saved = db.execute("SELECT token FROM accounts WHERE client_id=?",(client,)).fetchone()
        delivery = runner_client and expected and saved and saved["token"] == sealed and not v1_retired(db,client)
        if delivery:
            db.execute("INSERT INTO runner_session_pending VALUES ('account',?) ON CONFLICT DO NOTHING",(client,))
    if delivery:
        return back(deliver_pending(client))
    return redirect(url_for("overview",account=client),303)
