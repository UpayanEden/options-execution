"""Single WebSocket consumer for a provisioned account. Accept only market ticks from KiteTicker."""
import argparse
from datetime import datetime,timezone
import json
import logging
import os
from pathlib import Path
from queue import Empty,Full,Queue
from threading import Event
import time

from cryptography.fernet import Fernet
import psycopg
from psycopg.rows import dict_row

from engine_v2.core.market_data.bridge import SharedFeed


def listen(socket,feed,is_current,rejected,clock=lambda:datetime.now(timezone.utc)):
    inbox=Queue(maxsize=256)
    overrun=Event()
    def send(event,data=None):
        try:
            inbox.put_nowait((event,data,clock()))
        except Full:
            overrun.set()
    def opened(ws,_):
        ws.subscribe(list(feed.contracts))
        ws.set_mode(ws.MODE_FULL,list(feed.contracts))
        send("connected")
    def error(_,code,reason):
        # Kite may wrap a failed HTTP upgrade in WebSocket status 1006.
        text=str(reason).lower()
        invalid=code in (401,403) or any(x in text for x in ("401 unauthorized","403 forbidden","403 - forbidden","http status 403"))
        send("rejected" if invalid else "disconnected")
    socket.on_connect=opened
    socket.on_error=error
    socket.on_close=lambda *_:send("disconnected")
    socket.on_ticks=lambda _,ticks:send("ticks",ticks)
    socket.on_noreconnect=lambda *_:send("exhausted")
    # Order updates and text alerts never enter the recorder or snapshots.
    checked=0.
    socket.connect(threaded=True)
    try:
        while clock()<feed.end:
            if overrun.is_set():
                raise ValueError("Price feed queue saturated")
            if time.monotonic()>=checked:
                if not is_current():
                    return "session changed"
                checked=time.monotonic()+1
            try:
                event,data,at=inbox.get(timeout=.5)
            except Empty:
                continue
            if event=="rejected":
                rejected()
                return "session rejected"
            if event=="exhausted":
                return "disconnected"
            if event=="ticks":
                feed.ticks(data,at)
            else:
                getattr(feed,event)(at)
        feed.event("end",feed.end,clock())
        return "session ended"
    finally:
        try:
            feed.disconnected(clock())
        finally:
            socket.stop_retry()
            socket.close()


def serve(dsn,master,spool,snapshot,facts):
    from kiteconnect import KiteTicker
    # Broker transport diagnostics can include authenticated handshake URLs.
    logging.disable(logging.CRITICAL)
    os.environ["TZ"]="Asia/Kolkata"
    time.tzset()
    with psycopg.connect(dsn,autocommit=True,row_factory=dict_row) as db:
        db.execute("SET ROLE desk_feed")
        current=db.execute("SELECT * FROM desk_v2.feed_session()").fetchone()
        if not current:
            raise ValueError("A current shared session is required")
        if not db.execute("SELECT pg_try_advisory_lock(hashtextextended(%s,31)) AS locked",
                ("desk-price-stream/"+current["client_id"],)).fetchone()["locked"]:
            raise ValueError("Price stream already running")
        keyring=Fernet(os.environ["BROKER_KEY"].encode())
        key,_=json.loads(keyring.decrypt(current["credentials"]))
        socket=KiteTicker(key,keyring.decrypt(current["token"]).decode(),debug=False)
        feed=SharedFeed(json.loads(master.read_text()),spool,snapshot,lambda:json.loads(facts.read_text()))
        try:
            def still_current():
                return db.execute("SELECT EXISTS(SELECT FROM desk_v2.feed_session() WHERE generation=%s) AS ok",
                                  (current["generation"],)).fetchone()["ok"]
            def rejected():
                db.execute("SELECT desk_v2.reject_feed_session(%s)",(current["generation"],))
            return listen(socket,feed,still_current,rejected)
        finally:
            feed.close()


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    for flag in ("master","spool","snapshot","facts"):
        parser.add_argument("--"+flag,type=Path,required=True)
    args=parser.parse_args()
    try:
        outcome=serve(os.environ["DESK_FEED_URL"],args.master,args.spool,args.snapshot,args.facts)
    except Exception:
        parser.exit(1,"Price stream unavailable. Check the feed identity, session, master, coverage and storage.\n")
    print(outcome)
