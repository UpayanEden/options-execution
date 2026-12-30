"""PostgreSQL transactions for the dashboard and its read-only broker journal."""
from contextlib import contextmanager
import hashlib

from flask import abort, current_app, has_request_context, session


def enabled():
    return bool(current_app.config.get("DESK_DATABASE_URL"))


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


class Record(dict):
    """Keep named and positional access supported by existing dashboard renderers."""
    def __iter__(self):
        return iter(self.values())

    def __getitem__(self, key):
        return tuple(self.values())[key] if isinstance(key, int) else super().__getitem__(key)


def records(cursor):
    names = tuple(col.name for col in cursor.description or ())
    return lambda values: Record(zip(names, values))


class Database:
    def __init__(self, connection):
        self.connection = connection

    def execute(self, query, params=()):
        return self.connection.execute(query.replace("%", "%%").replace("?", "%s"), params)

    def executemany(self, query, params):
        with self.connection.cursor() as cursor:
            cursor.executemany(query.replace("%", "%%").replace("?", "%s"), params)


@contextmanager
def transaction():
    import psycopg
    web = has_request_context()
    dsn = current_app.config["DESK_DATABASE_URL" if web else "DESK_JOURNAL_URL"]
    if not dsn:
        raise RuntimeError("Database identity is not configured")
    with psycopg.connect(dsn, row_factory=records) as conn:
        conn.execute("SET LOCAL ROLE desk_runtime" if web else "SET LOCAL ROLE desk_journal")
        conn.execute("SET LOCAL search_path=desk_v2,pg_catalog")
        if web:
            actor = session["project"] + "/" + session["sub"]
            email, browser = session["email"], digest(session["logout_token"])
        else:
            actor, email, browser = "service:journal", "", ""
        conn.execute("SELECT set_config('desk.subject',%s,true),set_config('desk.email',%s,true),set_config('desk.browser',%s,true)", (actor,email,browser))
        yield Database(conn)


def authorize(db, client, write=False):
    role = db.execute("SELECT member_role(?)", (client,)).fetchone()[0]
    if role is None:
        abort(404)
    if write and role != "full":
        abort(403)
    return role


def lock(db, client):
    if isinstance(db, Database):
        db.execute("SELECT pg_advisory_xact_lock(hashtextextended(?,17))", (client,))
    else:
        db.execute("BEGIN IMMEDIATE")
