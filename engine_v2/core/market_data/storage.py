"""Append-only local recorder spool. Each consumed event is durable before requesting another."""
from contextlib import nullcontext
import json
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    session TEXT PRIMARY KEY, manifest TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    session TEXT NOT NULL REFERENCES sessions(session),
    seq INTEGER NOT NULL, kind TEXT NOT NULL, contract TEXT,
    ts TEXT NOT NULL, payload TEXT NOT NULL,
    PRIMARY KEY(session, seq)
);
CREATE INDEX IF NOT EXISTS event_times ON events(session, kind, contract, ts, seq);
"""


def canonical(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)


def connect(path):
    db = sqlite3.connect(path, timeout=15)
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=FULL")
    db.executescript(SCHEMA)
    return db


def save_manifest(db, header):
    session = header["session"]
    payload = canonical(header)
    with db:
        db.execute("INSERT INTO sessions VALUES (?,?) ON CONFLICT(session) DO NOTHING", (session, payload))
        if db.execute("SELECT manifest FROM sessions WHERE session=?", (session,)).fetchone()[0] != payload:
            raise ValueError("Session already exists with a different master or manifest")


def append(db, session, row):
    payload = canonical(row)
    with (nullcontext() if db.in_transaction else db):
        result = db.execute(
            "INSERT INTO events VALUES (?,?,?,?,?,?) ON CONFLICT(session,seq) DO NOTHING",
            (session, row["seq"], row["kind"], row.get("contract"), row["timestamp"], payload),
        )
        if result.rowcount == 0:
            prior = db.execute("SELECT payload FROM events WHERE session=? AND seq=?",
                               (session, row["seq"])).fetchone()[0]
            if prior != payload:
                raise ValueError("Conflicting feed event at an existing sequence")
