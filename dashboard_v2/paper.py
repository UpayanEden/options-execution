"""Account-scoped Iron Butterfly simulations. All prices come from the paper ticket."""

import hmac
import json
import re
import secrets
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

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

from strategy_book import seed
from zerodha_accounts import IST, database, get_account, owner

paper = Blueprint("paper", __name__, url_prefix="/paper/<client>/butterfly")
EXAMPLE = json.loads(
    (Path(__file__).parent / "strategy_data/butterfly_example.json").read_text()
)


def initialize(db):
    from pgstore import Database
    if isinstance(db, Database):
        return
    db.execute("""CREATE TABLE IF NOT EXISTS butterfly_paper (
        id TEXT PRIMARY KEY, owner TEXT NOT NULL, client TEXT NOT NULL, symbol TEXT NOT NULL,
        expiry TEXT NOT NULL, body INTEGER NOT NULL, width INTEGER NOT NULL, units INTEGER NOT NULL,
        credit INTEGER NOT NULL, opened TEXT NOT NULL, closed TEXT, revision INTEGER NOT NULL DEFAULT 0
    )""")
    db.execute(
        """CREATE INDEX IF NOT EXISTS butterfly_paper_scope ON butterfly_paper(owner,client,opened)"""
    )
    db.execute("""CREATE TABLE IF NOT EXISTS butterfly_mark (
        trade TEXT NOT NULL, revision INTEGER NOT NULL, stamp TEXT NOT NULL,
        debit INTEGER NOT NULL, kind TEXT NOT NULL, PRIMARY KEY(trade,revision)
    )""")


def prices(field, label):
    raw = request.form.get(field, "").strip()
    if not re.fullmatch(r"[0-9]{1,7}(?:\.[0-9]{1,2})?", raw):
        raise ValueError(
            f"Enter {label} as a nonnegative amount with up to two decimal places."
        )
    return int(Decimal(raw) * 100)


def check_token():
    if not hmac.compare_digest(
        session["logout_token"].encode(), request.form.get("csrf", "").encode()
    ):
        abort(403)


def load_trade(db, client, trade):
    row = db.execute(
        "SELECT * FROM butterfly_paper WHERE owner=? AND client=? AND id=?",
        (owner(), client, trade),
    ).fetchone()
    if row is None:
        abort(404)
    return row


def instruments(db, client):
    seed(db, (owner(), client))
    return dict(db.execute(
        "SELECT symbol,enabled FROM strategy_stock WHERE owner=? AND client=? "
        "AND strategy='butterfly' ORDER BY symbol", (owner(), client),
    ))


def render_book(client, selected=None, error=None, status=200):
    with database() as db:
        get_account(db, client)
        initialize(db)
        symbols = instruments(db, client)
        book = db.execute(
            "SELECT id,symbol,opened,closed FROM butterfly_paper WHERE owner=? AND client=? "
            "ORDER BY opened DESC,id DESC",
            (owner(), client),
        ).fetchall()
        selected = selected or (book[0]["id"] if book else "example")
        if selected == "example":
            model = dict(EXAMPLE, historical=True, closed=EXAMPLE["exit"])
            marks = []
        else:
            row = load_trade(db, client, selected)
            marks = db.execute(
                "SELECT * FROM butterfly_mark WHERE trade=? ORDER BY revision",
                (selected,),
            ).fetchall()
            points = [
                [m["stamp"], (row["credit"] - m["debit"]) * row["units"] / 100]
                for m in marks
            ]
            model = dict(
                symbol=row["symbol"],
                entry=row["opened"],
                expiry=row["expiry"],
                closed=row["closed"],
                lower=(row["body"] - row["width"]) / 100,
                body=row["body"] / 100,
                upper=(row["body"] + row["width"]) / 100,
                credit=row["credit"] / 100,
                qty=row["units"],
                points=points,
                net=points[-1][1],
                revision=row["revision"],
                historical=False,
            )
    session.update(desk_account=client, desk_strategy="butterfly")
    today = datetime.now(IST).date().isoformat()
    return render_template(
        "butterfly_paper.html",
        client=client,
        book=book,
        selected=selected,
        trade=model,
        marks=marks,
        symbols=symbols,
        today=today,
        error=error,
        ticket=secrets.token_hex(16),
    ), status


@paper.get("")
def book(client):
    return render_book(client, request.args.get("trade"))


@paper.post("/open")
def open_trade(client):
    check_token()
    ticket = request.form.get("ticket", "")
    if not re.fullmatch(r"[0-9a-f]{32}", ticket):
        abort(400)
    try:
        with database() as db:
            get_account(db, client)
            initialize(db)
            if db.execute(
                "SELECT 1 FROM butterfly_paper WHERE id=?", (ticket,)
            ).fetchone():
                load_trade(db, client, ticket)
            else:
                symbol = request.form.get("symbol", "")
                if symbol not in instruments(db, client):
                    raise ValueError("Choose an Iron Butterfly stock for this account.")
                try:
                    expiry = date.fromisoformat(request.form.get("expiry", ""))
                except ValueError:
                    raise ValueError("Choose a valid expiry date.") from None
                now = datetime.now(IST)
                if expiry < now.date():
                    raise ValueError("Choose today or a future expiry.")
                body = prices("body", "the body strike")
                width = prices("width", "the distance to each wing")
                credit = prices("credit", "the entry credit")
                if not 0 < credit < width < body:
                    raise ValueError(
                        "The entry credit must be positive and below the wing distance. The lower put strike must be positive."
                    )
                raw_units = request.form.get("units", "")
                if not re.fullmatch(r"[1-9][0-9]{0,5}", raw_units):
                    raise ValueError("Enter between 1 and 999,999 units per leg.")
                stamp = now.isoformat(timespec="microseconds")
                # Repeat submissions of one ticket create one position, even across workers.
                saved = db.execute(
                    "INSERT INTO butterfly_paper "
                    "(id,owner,client,symbol,expiry,body,width,units,credit,opened) VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                    (
                        ticket,
                        owner(),
                        client,
                        symbol,
                        expiry.isoformat(),
                        body,
                        width,
                        int(raw_units),
                        credit,
                        stamp,
                    ),
                )
                if saved.rowcount:
                    db.execute(
                        "INSERT INTO butterfly_mark VALUES (?,0,?,?,'Entry')",
                        (ticket, stamp, credit),
                    )
                else:
                    load_trade(db, client, ticket)
    except ValueError as exc:
        return render_book(client, error=str(exc), status=400)
    return redirect(url_for("paper.book", client=client, trade=ticket), 303)


@paper.post("/<trade_id>/update")
def update_trade(client, trade_id):
    check_token()
    try:
        with database() as db:
            get_account(db, client)
            initialize(db)
            row = load_trade(db, client, trade_id)
            action = request.form.get("action")
            if action not in ("mark", "close", "settle"):
                abort(400)
            now = datetime.now(IST)
            if action == "settle":
                if now.date().isoformat() < row["expiry"]:
                    raise ValueError(
                        "Expiry settlement is available on or after the expiry date."
                    )
                spot = prices("spot", "the underlying settlement price")
                debit = min(row["width"], abs(spot - row["body"]))
            else:
                if now.date().isoformat() > row["expiry"]:
                    raise ValueError(
                        "This paper trade has expired. Enter the expiry settlement price to close it."
                    )
                debit = prices("debit", "the four-leg buyback debit")
            stamp = now.isoformat(timespec="microseconds")
            updated = db.execute(
                "UPDATE butterfly_paper SET revision=revision+1,closed=? "
                "WHERE id=? AND owner=? AND client=? AND closed IS NULL AND revision=? RETURNING revision",
                (
                    None if action == "mark" else stamp,
                    trade_id,
                    owner(),
                    client,
                    request.form.get("revision", ""),
                ),
            ).fetchone()
            if updated:
                kind = {
                    "mark": "Mark",
                    "close": "Close",
                    "settle": "Expiry settlement",
                }[action]
                db.execute(
                    "INSERT INTO butterfly_mark VALUES (?,?,?,?,?)",
                    (trade_id, updated["revision"], stamp, debit, kind),
                )
            else:
                flash("The paper position has changed. Review its latest mark.")
    except ValueError as exc:
        return render_book(client, trade_id, error=str(exc), status=400)
    return redirect(url_for("paper.book", client=client, trade=trade_id), 303)
