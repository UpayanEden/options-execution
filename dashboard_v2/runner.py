"""Account-scoped access to the original runner over a forwarding-only Unix socket."""

import hashlib
import http.client
import re
import socket
import json
import secrets
from urllib.parse import urlencode

from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from zerodha_accounts import database, get_account, owner, viewing_shared_workspace

runner = Blueprint("runner", __name__)
VIEWS = {
    "overview": ("Runner overview", ""),
    "positions": ("Managed positions", "positions"),
    "book": ("Zerodha book", "zerodha/book"),
    "sheet": ("Order sheet", "order-sheet"),
    "exits": ("Exit activity", "dashboard/exit-activity"),
    "reports": ("Runner reports", "reports"),
    "alerts": ("Runner alerts", "alerts"),
    "logs": ("Event logs", "logs"),
    "config": ("Live configuration", "config"),
    "token": ("Runner token", "token"),
}
READ_PATHS = {
    "dashboard/summary",
    "positions",
    "pnl",
    "live_pnl",
    "position_details",
    "shift_cost",
    "position_margins",
    "margin_summary",
    "alerts",
    "logs",
    "health",
    "runner/status",
    "zerodha/positions",
    "order-sheet",
    "reports/download",
}
WRITE_PATHS = {
    "token/refresh",
    "config/capital",
    "config/lots",
    "runner/start",
    "runner/stop",
    "kill_switch/activate",
    "kill_switch/deactivate",
}


def runner_account(client):
    if current_app.config.get("DESK_DATABASE_URL"):
        return bool(client and hashlib.sha256(client.encode()).hexdigest() == current_app.config["RUNNER_CLIENT_HASH"])
    return (
        (session.get("email") == current_app.config["LIVE_RUNNER_OPERATOR"] or viewing_shared_workspace())
        and hashlib.sha256(client.encode()).hexdigest()
        == current_app.config["RUNNER_CLIENT_HASH"]
    )


def authorize(client):
    if not runner_account(client):
        abort(403)
    with database() as db:
        if not get_account(db, client)["token"]:
            abort(403)


@runner.app_context_processor
def navigation():
    if not session.get("sub") or request.endpoint in ("login", "google_login"):
        return {}
    with database() as db:
        rows = db.execute(
            "SELECT client_id, token IS NOT NULL AS verified FROM accounts "
            "WHERE owner=? ORDER BY valid_until DESC,client_id",
            (owner(),),
        ).fetchall()
    args = request.view_args or {}
    choice = args.get("client") or args.get("client_id") or session.get("desk_account")
    account = next(
        (row for row in rows if row["client_id"] == choice), rows[0] if rows else None
    )
    active = account["client_id"] if account else ""
    linked = bool(account and account["verified"] and runner_account(active))
    from strategy_book import STRATEGIES
    return dict(
        nav_strategies=STRATEGIES,
        nav_accounts=rows,
        nav_client=active,
        runner_linked=linked,
        runner_views=VIEWS,
        nav_strategy=args.get("strategy") or session.get("desk_strategy", "all"),
    )


class RunnerConnection(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.socket_path)


class EngineUnavailable(Exception):
    pass


def engine_request(path, *, method="GET", query="", body=None, headers=None):
    if current_app.config["VIEW_ONLY"] and method not in {"GET", "HEAD"}:
        abort(403, "V2 is read-only.")
    conn = RunnerConnection("localhost", timeout=23)
    conn.socket_path = current_app.config[
        "RUNNER_CONTROL_SOCKET" if method == "POST" else "RUNNER_SOCKET"
    ]
    target = "/config" if method == "POST" and path == "desk/config" else "/api/" + path
    try:
        conn.request(
            method,
            target + ("?" + query if query else ""),
            body=body,
            headers=headers or {},
        )
        result = conn.getresponse()
        return result.status, result.headers, result.read()
    except (OSError, http.client.HTTPException) as exc:
        raise EngineUnavailable("The execution service is unavailable.") from exc
    finally:
        conn.close()


def read_model(path, query=""):
    status, headers, body = engine_request(path, query=query)
    if status != 200 or "application/json" not in headers.get("Content-Type", ""):
        raise EngineUnavailable("The execution service could not load this view.")
    return json.loads(body)


def render_module(client, view, workspace=None):
    context = read_model(
        "desk/views/" + view,
        request.query_string.decode("ascii") if view == "logs" else "",
    )
    filename = {
        "overview": "dashboard",
        "book": "zerodha_book",
        "sheet": "order_sheet",
    }.get(view, view)
    # Workspace fields and engine position records have separate meanings.
    context.update(
        client=client,
        view=view,
        heading="Iron Condor" if workspace else VIEWS[view][0],
        execution_root=url_for("runner.panel", client=client, view="overview").rsplit(
            "/", 1
        )[0],
        workspace_journal=workspace,
    )
    from markupsafe import Markup

    context["render_workspace_journal"] = lambda data: Markup(
        render_template("workspace_journal.html", **data)
    )
    return render_template("execution/" + filename + ".html", **context)


@runner.route("/execution/<client>/<view>", methods=["GET", "POST"])
def panel(client, view):
    authorize(client)
    if view not in VIEWS:
        abort(404)
    session.update(desk_account=client, desk_strategy="condor")
    try:
        if request.method == "POST":
            if view != "config":
                abort(405)
            request.max_content_length = 256_000
            if not secrets.compare_digest(
                request.form.get("csrf", "").encode(), session["logout_token"].encode()
            ):
                abort(403)
            if read_model("desk/views/config")["revision"] != request.form.get(
                "revision"
            ):
                flash(
                    "Live configuration changed. Review the latest version before saving."
                )
                return redirect(url_for("runner.panel", client=client, view=view), 303)
            body = urlencode({"config_yaml": request.form.get("config_yaml", "")})
            status, _, result = engine_request(
                "desk/config",
                method="POST",
                body=body.encode(),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            flash(
                "Live configuration saved."
                if status in (302, 303)
                else "The runner rejected this configuration. Review the YAML before saving again."
            )
            return redirect(url_for("runner.panel", client=client, view=view), 303)
        return render_module(client, view)
    except EngineUnavailable as exc:
        return render_template(
            "runner_unavailable.html",
            problem=str(exc),
            client=client,
            heading=VIEWS[view][0],
        ), 503


@runner.get("/execution/<client>/exit-activity")
def exit_activity(client):
    authorize(client)
    try:
        return render_template(
            "execution/exit_activity.html",
            exits=read_model("desk/views/exits")["exits"],
        )
    except EngineUnavailable:
        abort(503)


def error_text(body):
    try:
        return (
            json.loads(body).get("error")
            or "The execution service rejected the change."
        )
    except (ValueError, AttributeError):
        return "The execution service rejected the change."


@runner.route("/execution/<client>/api/<path:path>", methods=["GET", "POST"])
def data(client, path):
    authorize(client)
    if request.method == "POST":
        if (
            request.headers.get("Origin")
            != "https://" + current_app.config["DASHBOARD_HOST"]
        ):
            abort(403)
        if path not in WRITE_PATHS and not re.fullmatch(
            r"order-sheet/[a-z][a-z-]{0,39}", path
        ):
            abort(404)
        request.max_content_length = 256_000
    elif path not in READ_PATHS:
        abort(404)
    headers = {
        k: request.headers[k]
        for k in ("Content-Type", "X-Order-Sheet-Key")
        if k in request.headers
    }
    try:
        status, output, body = engine_request(
            path,
            method=request.method,
            query=request.query_string.decode("ascii"),
            body=request.get_data() if request.method == "POST" else None,
            headers=headers,
        )
    except EngineUnavailable as exc:
        return {"error": str(exc)}, 503
    kind = output.get("Content-Type", "")
    if "application/json" not in kind and not (
        path == "reports/download"
        and status == 200
        and output.get("Content-Disposition")
    ):
        return {
            "error": "The execution service rejected the request."
        }, status if status >= 400 else 502
    response = Response(body, status=status, content_type=kind)
    if output.get("Content-Disposition"):
        response.headers["Content-Disposition"] = output["Content-Disposition"]
    return response
