"""Read a session JSONL stream and report freshness gaps from its durable spool."""
from bisect import bisect_left
from contextlib import closing
from datetime import datetime
import json
from itertools import chain

from .models import manifest, validate_event
from .storage import append, connect, save_manifest


def _intervals(rows, horizon):
    starts, ends = [], []
    start = None
    for kind, at in rows:
        if kind in ("disconnected", "unsubscribed"):
            if start is None:
                start = at
        elif start is not None:
            starts.append(start)
            ends.append(at)
            start = None
    if start is not None:
        starts.append(start)
        ends.append(horizon)
    return starts, ends


def _overlaps(intervals, start, end):
    starts, ends = intervals
    index = bisect_left(starts, end) - 1
    return index >= 0 and ends[index] > start


def _seconds(start, end):
    first = datetime.fromisoformat(start.replace("Z", "+00:00"))
    last = datetime.fromisoformat(end.replace("Z", "+00:00"))
    return (last - first).total_seconds()


def report(db, header):
    session = header["session"]
    # A single read snapshot keeps the horizon, counts and gap list consistent.
    db.execute("BEGIN")
    try:
        count, horizon, ended = db.execute(
            "SELECT count(CASE WHEN kind IN ('quote','spot') THEN 1 END), max(ts), max(kind='end') "
            "FROM events WHERE session=?", (session,),
        ).fetchone()
        horizon = horizon or header["open"]
        transport = _intervals(db.execute(
            "SELECT kind,ts FROM events WHERE session=? AND kind IN ('connected','disconnected') "
            "ORDER BY ts,seq", (session,)), horizon)
        outages = [
            dict(start=a, end=b, seconds=_seconds(a, b))
            for a, b in zip(*transport) if _seconds(a, b) > 60
        ]
        gaps = []
        unobserved = []
        for contract in sorted(c["id"] for c in header["contracts"]):
            subscription = _intervals(db.execute(
                "SELECT kind,ts FROM events WHERE session=? AND contract=? "
                "AND kind IN ('subscribed','unsubscribed') ORDER BY ts,seq", (session, contract)), horizon)
            times = db.execute(
                "SELECT ts FROM events WHERE session=? AND kind IN ('quote','spot') AND contract=? ORDER BY ts,seq",
                (session, contract))
            first = next(times, None)
            if first is None:
                unobserved.append(contract)
            observations = chain([first] if first else [], times, [(horizon,)])
            previous = header["open"]
            for at, in observations:
                seconds = _seconds(previous, at)
                if seconds > 60:
                    reason = "no_fresh_quote"
                    if _overlaps(transport, previous, at):
                        reason = "transport_disconnect"
                    elif _overlaps(subscription, previous, at):
                        reason = "subscription_inactive"
                    gaps.append(dict(contract=contract, start=previous, end=at, seconds=seconds, reason=reason))
                previous = at
        return dict(session=session, source=header["source"], master=header["master"],
                    session_complete=bool(ended), coverage_complete=bool(ended) and not (gaps or unobserved or outages),
                    unobserved_contracts=unobserved, feed_outages=outages,
                    observed_until=horizon, quote_count=count, gaps=gaps)
    finally:
        db.rollback()


def record(lines, database):
    stream = iter(lines)
    first = next(stream, None)
    if not first:
        raise ValueError("Missing session header")
    header, contracts = manifest(json.loads(first))
    with closing(connect(database)) as db:
        save_manifest(db, header)
        for line in stream:
            event = validate_event(json.loads(line), header, contracts)
            append(db, header["session"], event)
        return report(db, header)
