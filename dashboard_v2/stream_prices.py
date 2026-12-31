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


def listen(socket,feed,is_current,rejected,clock=lambda:datetime.now(timezone.utc),*,additional=(),start_extra=None):
    """Combine partitions of the account universe. A dropped connection invalidates the shared snapshot."""
    sockets=(socket,*additional)
    tokens=list(feed.contracts)
    if not 1<=len(sockets)<=3 or len(sockets)!=(len(tokens)+2999)//3000:
        raise ValueError("Incomplete account stream coverage")
    inbox=Queue(maxsize=1024)
    overrun=Event()
    active=set()
    def bind(ws,index):
        partition=tokens[index*3000:(index+1)*3000]
        def send(event,data=None):
            try:
                inbox.put_nowait((index,event,data,clock()))
            except Full:
                overrun.set()
        def opened(client,_):
            client.subscribe(partition)
            client.set_mode(client.MODE_FULL,partition)
            send("connected")
        def error(_,code,reason):
            text=str(reason).lower()
            invalid=code in (401,403) or any(x in text for x in ("401 unauthorized","403 forbidden","403 - forbidden","http status 403"))
            send("rejected" if invalid else "disconnected")
        ws.on_connect=opened
        ws.on_error=error
        ws.on_close=lambda *_:send("disconnected")
        ws.on_ticks=lambda _,ticks:send("ticks",ticks)
        ws.on_noreconnect=lambda *_:send("exhausted")
    for index,ws in enumerate(sockets):
        bind(ws,index)
    checked=0.
    try:
        socket.connect(threaded=True)
        for ws in additional:
            if start_extra is None:
                from twisted.internet import reactor
                reactor.callFromThread(ws.connect,threaded=True)
            else:
                start_extra(ws)
        while clock()<feed.end:
            if overrun.is_set():
                raise ValueError("Price feed queue saturated")
            if time.monotonic()>=checked:
                if not is_current():
                    return "session changed"
                checked=time.monotonic()+1
            try:
                index,event,data,at=inbox.get(timeout=.5)
            except Empty:
                continue
            if event=="rejected":
                rejected()
                return "session rejected"
            if event=="exhausted":
                return "disconnected"
            if event=="connected":
                if index not in active:
                    active.add(index)
                    if len(active)==len(sockets):
                        feed.connected(at)
            elif event=="disconnected":
                if len(active)==len(sockets):
                    feed.disconnected(at)
                active.discard(index)
            elif event=="ticks" and len(active)==len(sockets):
                feed.ticks(data,at)
        feed.event("end",feed.end,clock())
        return "session ended"
    finally:
        try:
            feed.disconnected(clock())
        finally:
            for ws in sockets:
                ws.stop_retry()
                ws.close()


def recording_master(spec, cash, options):
    """Require a mapped spot and both listed option sides for every requested symbol and expiry."""
    from hashlib import sha256
    from engine_v2.core.market_data.models import manifest
    targets=spec["expiries"]
    if not targets or set(targets)!=set(spec["freeze"]):
        raise ValueError("Incomplete recording universe")
    expiries={symbol:{v} if isinstance(v,str) else set(v) for symbol,v in targets.items()}
    contracts=[]
    matched={symbol:set() for symbol in targets}
    sides={}
    def add(row,symbol,kind):
        contract=dict(id=row["tradingsymbol"],exchange=row["exchange"],underlying=symbol,type=kind,
                      feed_id=str(row["instrument_token"]),lot=row["lot_size"],tick=str(row["tick_size"]))
        if kind!="SPOT":
            sides.setdefault((symbol,str(row["expiry"])),set()).add(kind)
            contract.update(expiry=str(row["expiry"]),strike=str(row["strike"]),freeze=spec["freeze"][symbol])
        contracts.append(contract)
        matched[symbol].add(kind)
    for row in cash:
        symbol=row["tradingsymbol"]
        if symbol in targets and row["exchange"]=="NSE" and row["segment"]=="NSE" and row["instrument_type"]=="EQ":
            add(row,symbol,"SPOT")
    for row in options:
        symbol=row["name"]
        if (symbol in targets and row["exchange"]=="NFO" and row["segment"]=="NFO-OPT"
            and str(row["expiry"]) in expiries[symbol] and row["instrument_type"] in ("PE","CE")):
            add(row,symbol,row["instrument_type"])
    if (any(kinds!={"SPOT","PE","CE"} for kinds in matched.values()) or
            any(sides.get((s,e))!={"PE","CE"} for s in expiries for e in expiries[s])):
        raise ValueError("Broker master does not cover every requested stock and expiry")
    contracts.sort(key=lambda row:(row["underlying"],row["id"]))
    version=sha256(json.dumps(contracts,sort_keys=True).encode()).hexdigest()[:20]
    raw=dict(kind="session",version=1,session="kite-"+spec["day"]+"-"+version,source="kite-market",
             master=version,open=spec["open"],close=spec["close"],contracts=contracts)
    manifest(raw)
    return raw


def serve(dsn,master,spool,snapshot,facts,*,universe=None):
    from kiteconnect import KiteConnect, KiteTicker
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
        reference=None
        if universe is not None:
            from zoneinfo import ZoneInfo
            now=datetime.now(timezone.utc)
            spec=json.loads(universe.read_text())
            if (spec["day"]!=now.astimezone(ZoneInfo("Asia/Kolkata")).date().isoformat()
                    or not datetime.fromisoformat(spec["open"])<=now<datetime.fromisoformat(spec["close"])):
                raise ValueError("Recording session is outside its verified window")
            api=KiteConnect(api_key=key,timeout=8,debug=False)
            api.set_access_token(keyring.decrypt(current["token"]).decode())
            if api.profile().get("user_id")!=current["client_id"]:
                raise ValueError("Feed account mismatch")
            raw=recording_master(spec,api.instruments("NSE"),api.instruments("NFO"))
            if all(k in spec for k in ("ban_sha256","freeze_sha256")):
                from market_service import day_reference
                from datetime import date
                import re
                if not all(re.fullmatch(r"[0-9a-f]{64}",spec[k]) for k in ("ban_sha256","freeze_sha256")):
                    raise ValueError("Invalid reference digest")
                listed=[(s,date.fromisoformat(e)) for s,dates in spec["expiries"].items() for e in dates]
                checked=day_reference(date.fromisoformat(spec["day"]),listed,
                        (universe.parent/(spec["ban_sha256"]+".csv")).read_bytes(),
                        (universe.parent/(spec["freeze_sha256"]+".csv")).read_bytes())
                if checked!=spec:
                    raise ValueError("Session reference differs from the exchange files")
                reference={k:spec[k] for k in ("day","open","close","ban","ban_sha256","freeze_sha256")}
                reference["master"]=raw["master"]
        else:
            raw=json.loads(master.read_text())
        feed=SharedFeed(raw,spool,snapshot,lambda:json.loads(facts.read_text()),reference=reference)
        try:
            def still_current():
                return db.execute("SELECT EXISTS(SELECT FROM desk_v2.feed_session() WHERE generation=%s) AS ok",
                                  (current["generation"],)).fetchone()["ok"]
            def rejected():
                db.execute("SELECT desk_v2.reject_feed_session(%s)",(current["generation"],))
            token=keyring.decrypt(current["token"]).decode()
            sockets=[KiteTicker(key,token,debug=False) for _ in range((len(feed.contracts)+2999)//3000)]
            return listen(sockets[0],feed,still_current,rejected,additional=sockets[1:])
        finally:
            feed.close()


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    source=parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--master",type=Path)
    source.add_argument("--universe",type=Path)
    for flag in ("spool","snapshot","facts"):
        parser.add_argument("--"+flag,type=Path,required=True)
    args=parser.parse_args()
    try:
        outcome=serve(os.environ["DESK_FEED_URL"],args.master,args.spool,args.snapshot,args.facts,universe=args.universe)
    except Exception:
        parser.exit(1,"Price stream unavailable. Check the feed identity, session, master, coverage and storage.\n")
    print(outcome)
