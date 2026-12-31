"""Deliver an authorized Kite login over the dedicated session socket."""
import hashlib
import json
import socket
import time

from flask import current_app, session


def has_shared_renewal_grant():
    from zerodha_accounts import viewing_shared_workspace

    return viewing_shared_workspace() and session["email"] == current_app.config["SHARED_WORKSPACE_RENEWER"]


def can_renew_runner(client):
    config = current_app.config
    if config.get("DESK_DATABASE_URL"):
        from zerodha_accounts import database
        with database() as db:
            role = db.execute("SELECT member_role(?)", (client,)).fetchone()[0]
        return bool(role=="full" and config["RUNNER_KITE_KEY_HASH"] and hashlib.sha256(client.encode()).hexdigest()==config["RUNNER_CLIENT_HASH"])
    return bool(config["RUNNER_KITE_KEY_HASH"]
                and (session.get("email") == config["LIVE_RUNNER_OPERATOR"] or has_shared_renewal_grant())
                and hashlib.sha256(client.encode()).hexdigest() == config["RUNNER_CLIENT_HASH"])


def login_problem(client, api_key):
    expected = current_app.config["RUNNER_KITE_KEY_HASH"]
    if not expected:
        return None
    matches = hashlib.sha256(api_key.encode()).hexdigest() == expected
    if matches and not can_renew_runner(client):
        return "Renew this live Kite app from an authorized workspace."
    if can_renew_runner(client) and not matches:
        return "This account’s saved Kite app differs from the live runner’s app."
    return None


def send_session(token):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
        channel.settimeout(12)
        channel.connect(current_app.config["RUNNER_SESSION_SOCKET"])
        channel.sendall(json.dumps({"access_token": token}).encode() + b"\n")
        channel.shutdown(socket.SHUT_WR)
        with channel.makefile("rb") as reply:
            return reply.readline(32) == b"saved\n"


def v1_retired(db, client):
    return bool(current_app.config.get("DESK_DATABASE_URL") and db.execute(
        "SELECT EXISTS(SELECT FROM mode_settings WHERE client_id=? AND v1_fenced IS NOT NULL)",(client,)
    ).fetchone()[0])


def deliver_pending(client):
    from zerodha_accounts import cipher, database, owner

    if not can_renew_runner(client):
        return "This login cannot renew the live session."
    key = owner(), client
    with database() as db:
        # Serialize delivery with publication of a newer callback. Always retry the latest token.
        from pgstore import lock
        lock(db,client)
        if v1_retired(db,client):
            return "V2 manages this account’s daily session."
        row = db.execute("SELECT a.token,a.valid_until FROM accounts a JOIN runner_session_pending p "
                         "USING(owner,client_id) WHERE owner=? AND client_id=?", key).fetchone()
        if not row:
            return "There is no pending token to send."
        if row["valid_until"] <= time.time():
            return "The saved session expired. Choose Connect for a new daily login."
        try:
            saved = send_session(cipher().decrypt(row["token"]).decode())
        except OSError:
            saved = False
        if not saved:
            return "V2 saved the session. Live runner confirmation is pending. Use Retry on Zerodha accounts."
        db.execute("DELETE FROM runner_session_pending WHERE owner=? AND client_id=?", key)
    return f"{client} connected. The daily token is saved in V2 and the live runner."
