import os
import secrets
from datetime import timedelta

from flask import Flask, abort, redirect, render_template, request, session, url_for
from google.auth import exceptions
from google.auth.transport.requests import Request
from google.oauth2 import id_token

from zerodha_accounts import can_view_shared_workspace, init_accounts, viewing_shared_workspace
from strategies import desk, workspace
from account_monitor import monitor
from runner_session import can_renew_runner, has_shared_renewal_grant
from runner import runner
from paper import paper


def create_app():
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=os.environ["SESSION_SECRET"],
        SESSION_COOKIE_NAME="__Host-strategy-v2",
        SESSION_COOKIE_SECURE=True,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_REFRESH_EACH_REQUEST=False,
        PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
        MAX_CONTENT_LENGTH=16384,
        VIEW_ONLY=os.getenv("V2_VIEW_ONLY", "1") != "0",
        RUNNER_CONTROL_SOCKET=os.getenv("RUNNER_CONTROL_SOCKET", "/run/strategy-runner-link/runner.sock"),
        RUNNER_SOCKET=os.getenv("RUNNER_SOCKET", "/run/strategy-engine-link/engine.sock"),
        RUNNER_KITE_KEY_HASH=os.getenv("RUNNER_KITE_KEY_HASH", ""),
        RUNNER_SESSION_SOCKET="/run/strategy-session-link/session.sock",
        RUNNER_CLIENT_HASH=os.getenv("RUNNER_CLIENT_HASH", ""),
        SHARED_WORKSPACE_OWNER=os.getenv("SHARED_WORKSPACE_OWNER", "").strip(),
        SHARED_WORKSPACE_RENEWER=os.getenv("SHARED_WORKSPACE_RENEWER", "").strip().lower(),
        SHARED_WORKSPACE_EDITOR=os.getenv("SHARED_WORKSPACE_EDITOR", "").strip().lower(),
        SHARED_WORKSPACE_VIEWER=os.getenv("SHARED_WORKSPACE_VIEWER", "").strip().lower(),
        LIVE_RUNNER_OPERATOR=os.getenv("LIVE_RUNNER_OPERATOR", "").strip().lower(),
    )
    project_id = os.getenv("FIREBASE_PROJECT_ID", "").strip()
    firebase_config = {
        "projectId": project_id,
        "apiKey": os.getenv("FIREBASE_API_KEY", "").strip(),
        "authDomain": os.getenv("FIREBASE_AUTH_DOMAIN", "").strip() or f"{project_id}.firebaseapp.com",
        "appId": os.getenv("FIREBASE_APP_ID", "").strip(),
    }
    emails = {email.strip().lower() for email in os.getenv("ALLOWED_EMAILS", "").split(",") if email.strip()}
    app.config["DESK_ALLOWED_EMAILS"] = emails
    ready = bool(all(firebase_config.values()) and emails)

    def signed_in():
        return (ready and session.get("project") == project_id and session.get("sub")
                and session.get("email") in emails)

    @app.before_request
    def require_login():
        if request.endpoint in {"login", "google_login", "static", "favicon"}:
            return
        if request.endpoint is None and not request.path.startswith("/api/"):
            return  # Let Flask return its ordinary 404 or 405 for an unmatched route.
        if signed_in():
            return
        if session.get("sub"):
            session.clear()
        if request.method in {"GET", "HEAD"} and not request.path.startswith("/api/"):
            return redirect(url_for("login"))
        abort(401)

    workspace_edits = {"desk.refresh", "desk.toggle_workspace_stock", "paper.open_trade", "paper.update_trade"}
    session_actions = {"google_login", "logout", "switch_workspace"}
    broker_actions = {"accounts.add", "accounts.connect", "accounts.retry_session"}

    def has_editor_grant():
        return can_view_shared_workspace() and session["email"] == app.config["SHARED_WORKSPACE_EDITOR"]

    @app.before_request
    def protect_viewer():
        if app.config.get("DESK_DATABASE_URL"):
            if not signed_in():
                return
            from account_access import protect_account_request
            return protect_account_request()
        if not app.config["VIEW_ONLY"]:
            return
        shared = viewing_shared_workspace()
        if shared and request.endpoint == "accounts.callback" and not has_shared_renewal_grant():
            abort(403)
        if request.method in {"GET", "HEAD", "OPTIONS"} or request.endpoint in session_actions:
            return
        if request.endpoint in workspace_edits and (not shared or has_editor_grant()):
            return
        if shared and request.endpoint in {"accounts.connect", "accounts.retry_session"}:
            if can_renew_runner(request.view_args["client_id"]):
                return
        if not shared and request.endpoint in broker_actions:
            return
        abort(403, "This action is unavailable in this workspace.")

    @app.context_processor
    def viewer_context():
        if app.config.get("DESK_DATABASE_URL"):
            from flask import g
            return dict(account_workspace=True, view_only=True, has_shared_workspace=False,
                        shared_workspace=False, workspace_editable=getattr(g,"account_role",None)=="full")
        shared = viewing_shared_workspace()
        editor = has_editor_grant()
        owner_scope = f"{session.get('project')}/{session.get('sub')}"
        return {"view_only": app.config["VIEW_ONLY"], "has_shared_workspace": can_view_shared_workspace(),
                "shared_workspace": shared, "shared_editor": editor,
                "workspace_editable": not shared or editor,
                "owns_shared_workspace": bool(app.config["SHARED_WORKSPACE_VIEWER"]
                                              and owner_scope == app.config["SHARED_WORKSPACE_OWNER"])}

    @app.post("/workspace/switch")
    def switch_workspace():
        if not can_view_shared_workspace() or not secrets.compare_digest(
                session["logout_token"].encode(), request.form.get("csrf", "").encode()):
            abort(403)
        scope = request.form.get("scope")
        if scope not in {"shared", "personal"}:
            abort(400)
        session.update(workspace_scope=scope, logout_token=secrets.token_urlsafe(32))
        session.pop("desk_account", None)
        session.pop("desk_strategy", None)
        return redirect(url_for("overview"), code=303)

    @app.after_request
    def protect_response(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Cross-Origin-Opener-Policy"] = "same-origin-allow-popups"
        response.headers["Referrer-Policy"] = ("no-referrer" if request.path.startswith("/accounts")
                                               else "strict-origin-when-cross-origin")
        return response

    def login_page(message=None, status=200):
        if session.get("sub"):
            session.clear()
        if not session.get("challenge"):
            session["challenge"] = secrets.token_urlsafe(32)
        return render_template("login.html", firebase_config=firebase_config if ready else None, message=message), status

    @app.get("/favicon.ico")
    def favicon():
        return "", 204

    @app.get("/login")
    def login():
        if signed_in():
            return redirect(url_for("overview"))
        return login_page()

    @app.post("/auth/google")
    def google_login():
        if not ready:
            return login_page("Google sign-in is awaiting configuration.", 503)
        challenge = session.get("challenge")
        payload = request.get_json(silent=True)
        credential = payload.get("credential") if isinstance(payload, dict) else None
        if (not challenge or request.headers.get("X-Login-Challenge") != challenge
                or not isinstance(credential, str) or not credential):
            return login_page("Your sign-in request expired. Please try again.", 400)
        try:
            claims = id_token.verify_firebase_token(credential, Request(), audience=project_id)
        except exceptions.TransportError:
            return login_page("Google is temporarily unavailable. Please try again.", 503)
        except (ValueError, exceptions.GoogleAuthError):
            return login_page("Google could not verify this sign-in. Please try again.", 401)
        if not claims.get("sub") or claims.get("iss") != f"https://securetoken.google.com/{project_id}":
            return login_page("Your sign-in request expired. Please try again.", 401)
        email = claims.get("email", "").lower()
        provider = claims.get("firebase", {})
        if (claims.get("email_verified") is not True or email not in emails
                or provider.get("sign_in_provider") != "google.com" or provider.get("tenant")):
            return login_page("This Google account does not have dashboard access.", 403)
        session.clear()
        session.permanent = True
        session.update(project=project_id, sub=claims["sub"], email=email, logout_token=secrets.token_urlsafe(32))
        return "", 204

    @app.get("/")
    def overview():
        if app.config.get("DESK_DATABASE_URL"):
            from desk_console import overview as account_desk
            return account_desk()
        return workspace()

    @app.post("/logout")
    def logout():
        if not secrets.compare_digest(session["logout_token"].encode(), request.form.get("token", "").encode()):
            abort(403)
        session.clear()
        return redirect(url_for("login"), code=303)

    app.register_blueprint(paper)
    app.register_blueprint(runner)
    app.register_blueprint(monitor)
    app.register_blueprint(desk)
    init_accounts(app)
    if app.config["DESK_DATABASE_URL"]:
        from account_access import people
        app.register_blueprint(people)
        from desk_console import console
        app.register_blueprint(console)
        @app.context_processor
        def console_header():
            if not signed_in():
                return {}
            from pgstore import transaction
            from desk_console import header
            args=request.view_args or {}
            with transaction() as db:
                rows=[r[0] for r in db.execute("SELECT client_id FROM accounts ORDER BY client_id")]
                client=args.get("client") or args.get("client_id") or session.get("desk_account")
                client=client if client in rows else (rows[0] if rows else None)
                return {"bar":header(db,client) if client else None}
    return app
