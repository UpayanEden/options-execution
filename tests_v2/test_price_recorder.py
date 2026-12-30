import json
import sqlite3
from datetime import datetime, timedelta

import pytest

from engine_v2.core.market_data.recorder import record
from engine_v2.simulated_session import simulated_day


def lines(events):
    return (json.dumps(event) + "\n" for event in events)


def test_simulated_full_session_and_idempotent_restart(tmp_path):
    db = tmp_path / "prices.sqlite3"
    events = list(simulated_day())
    report = record(lines(events), db)
    assert report["session_complete"]
    assert report["quote_count"] == 1120
    assert report["gaps"] == [
        {"contract": "DEMO-CE", "start": "2026-01-05T04:29:00.000000Z",
         "end": "2026-01-05T04:32:00.000000Z", "seconds": 180, "reason": "transport_disconnect"},
        {"contract": "DEMO-CE", "start": "2026-01-05T05:44:00.000000Z",
         "end": "2026-01-05T05:47:00.000000Z", "seconds": 180, "reason": "subscription_inactive"},
        {"contract": "DEMO-PE", "start": "2026-01-05T04:29:00.000000Z",
         "end": "2026-01-05T04:32:00.000000Z", "seconds": 180, "reason": "transport_disconnect"},
        {"contract": "DEMO-SPOT", "start": "2026-01-05T04:29:00.000000Z",
         "end": "2026-01-05T04:32:00.000000Z", "seconds": 180, "reason": "transport_disconnect"},
    ]
    assert record(lines(events), db) == report
    with sqlite3.connect(db) as con:
        assert con.execute("SELECT COUNT(*) FROM events WHERE kind='quote'").fetchone()[0] == report["quote_count"]
        stored = json.loads(con.execute("SELECT payload FROM events WHERE kind='quote' ORDER BY seq LIMIT 1").fetchone()[0])
        assert stored["bid_size"] == 50 and stored["ask_size"] == 75
        assert stored["received_at"].endswith("Z") and stored["last"] == "100.00"


def test_edges_and_no_quotes_are_explicit(tmp_path):
    header, *body = simulated_day()
    quotes = [e for e in body if e["kind"] == "quote" and e["contract"] == "DEMO-PE"]
    middle = quotes[len(quotes)//2]
    report = record(lines([header, middle, body[-1]]), tmp_path / "edges.db")
    pe = [g for g in report["gaps"] if g["contract"] == "DEMO-PE"]
    assert len(pe) == 2 and all(g["reason"] == "no_fresh_quote" for g in pe)
    assert sum(g["seconds"] for g in pe) == 375 * 60
    assert any(g["seconds"] == 375 * 60 and g["contract"] == "DEMO-CE" for g in report["gaps"])


def test_interrupted_input_resume_and_conflicting_replay(tmp_path):
    db = tmp_path / "resume.db"
    header, *events = simulated_day()
    prefix = events[:10]
    interrupted = record(lines([header, *prefix]), db)
    assert not interrupted["session_complete"]
    with pytest.raises(ValueError):
        record(lines([header, dict(prefix[0], bid="0.01")]), db)
    with pytest.raises(ValueError):
        record(lines([dict(header, source="OTHER")]), db)
    assert record(lines([header, *prefix]), db) == interrupted
    assert record(lines([header, *reversed(prefix), *events[len(prefix):]]), db)["session_complete"]


def test_invalid_data_and_exact_gap_boundary(tmp_path):
    header, *body = simulated_day()
    q = body[0]
    db = tmp_path / "boundaries.db"
    for change in ({"bid": "NaN"}, {"bid": "1100"}, {"seq": -1}, {"bid_size": -1},
                   {"contract": "MISSING"}, {"timestamp": "2000-01-01T00:00:00Z"}):
        with pytest.raises(ValueError):
            record(lines([header, dict(q, **change)]), db)
    open_at = datetime.fromisoformat(header["open"])
    change = open_at + timedelta(seconds=60, microseconds=1)
    q2 = dict(q, seq=999, timestamp=change.isoformat(), received_at=change.isoformat())
    rep = record(lines([header,q,q2]), db)
    assert any(g["seconds"] == 60.000001 for g in rep["gaps"])


def test_process_death_after_a_consumed_event_preserves_it(tmp_path):
    import subprocess
    import sys

    db = tmp_path / "interrupted.db"
    # Terminate between feed reads without running Python or sqlite cleanup.
    child = """
import json, os, sys
from engine_v2.simulated_session import simulated_day
from engine_v2.core.market_data.recorder import record
def interrupted():
    for index, event in enumerate(simulated_day()):
        if index == 10:
            os._exit(17)
        yield json.dumps(event)
record(interrupted(), sys.argv[1])
"""
    proc = subprocess.run([sys.executable, "-c", child, str(db)], timeout=15)
    assert proc.returncode == 17
    with sqlite3.connect(db) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert conn.execute("SELECT count(*) FROM events").fetchone()[0] == 9
    assert record(lines(simulated_day()), db)["quote_count"] == 1120


def test_recorded_disconnect_survives_delayed_quote_backfill(tmp_path):
    header, *events = simulated_day()
    before = next(e for e in events if e["kind"] == "disconnected")
    after = next(e for e in events if e["kind"] == "connected")
    arrived = dict(events[0], seq=10000, timestamp=before["timestamp"], received_at=after["timestamp"])
    result = record(lines([header, *events, arrived]), tmp_path / "late.db")
    assert result["feed_outages"] == [
        dict(start="2026-01-05T04:30:00.000000Z", end="2026-01-05T04:32:00.000000Z", seconds=120)
    ]
    assert not result["coverage_complete"]


def test_fresh_heartbeat_does_not_substitute_for_an_unobserved_contract(tmp_path):
    header, *events = simulated_day()
    header = dict(header, close=header["open"].replace("03:45", "03:46"))
    end = dict(events[-1], timestamp=header["close"], received_at=header["close"])
    result = record(lines([header, events[0], end]), tmp_path / "quiet.db")
    assert result["gaps"] == []  # Exactly sixty seconds.
    assert result["unobserved_contracts"] == ["DEMO-CE", "DEMO-PE"]
    assert not result["coverage_complete"]
