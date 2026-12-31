"""Collect the configured account's market data per trading session, including after token renewal."""
import csv
from datetime import date, datetime, time as day_time
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from zoneinfo import ZoneInfo

import psycopg
import requests

from engine_v2.core.market_data.bridge import atomic

IST=ZoneInfo("Asia/Kolkata")
BASE_URL="https://archives.nseindia.com/content/fo/"


def exchange_file(filename):
    response=requests.get(BASE_URL+filename,timeout=(5,15),allow_redirects=False)
    response.raise_for_status()
    if response.status_code!=200 or len(response.content)>4_000_000:
        raise ValueError("Exchange reference unavailable")
    return response.content


def day_reference(day,targets,ban_data,freeze_data):
    lines=ban_data.decode("utf-8-sig").strip().splitlines()
    header=re.fullmatch(r"Securities in Ban For Trade Date ([0-9]{2}-[A-Za-z]{3}-[0-9]{4}):?",lines[0].strip(),re.I) if lines else None
    if not header or datetime.strptime(header[1],"%d-%b-%Y").date()!=day:
        raise ValueError("The exchange ban list is for another session")
    banned=[]
    for row in csv.reader(lines[1:]):
        if not row or (len(row)==1 and row[0].strip().upper() in {"NIL","NONE"}):
            continue
        if len(row)!=2 or not row[0].strip().isdigit() or not re.fullmatch(r"[A-Z0-9.&_-]+",row[1].strip()):
            raise ValueError("Unrecognized ban-list row")
        banned.append(row[1].strip())
    reader=csv.DictReader(StringIO(freeze_data.decode("utf-8-sig")))
    reader.fieldnames=[x.strip() for x in reader.fieldnames or []]
    limits={}
    for row in reader:
        symbol=row["SYMBOL"].strip()
        if symbol in limits:
            raise ValueError("Ambiguous exchange freeze quantity")
        limits[symbol]=int(row["VOL_FRZ_QTY"].strip())
    expiries={}
    for symbol,expiry in targets:
        if expiry>=day:
            if limits.get(symbol,0)<=0:
                raise ValueError("No confirmed freeze quantity for requested stock")
            expiries.setdefault(symbol,[]).append(expiry.isoformat())
    if not expiries:
        raise ValueError("No unexpired recording targets")
    return dict(day=day.isoformat(),open=datetime.combine(day,day_time(9,15),IST).isoformat(),
                close=datetime.combine(day,day_time(15,30),IST).isoformat(),expiries=expiries,
                freeze={s:limits[s] for s in expiries},ban=sorted(banned),
                ban_sha256=sha256(ban_data).hexdigest(),freeze_sha256=sha256(freeze_data).hexdigest())


def targets_for_session():
    with psycopg.connect(os.environ["DESK_FEED_URL"],connect_timeout=5) as db:
        db.execute("SET TRANSACTION READ ONLY")
        db.execute("SET LOCAL ROLE desk_feed")
        if not db.execute("SELECT EXISTS(SELECT FROM desk_v2.feed_session())").fetchone()[0]:
            raise ValueError("Renew the account session")
        return db.execute("SELECT symbol,expiry FROM desk_v2.feed_targets() ORDER BY symbol,expiry").fetchall()


def main():
    data=Path("/var/lib/market")
    previous=None
    def status(value):
        nonlocal previous
        if previous!=value:
            print(value,flush=True)
            previous=value
    while True:
        now=datetime.now(IST)
        if not day_time(9,15)<=now.time()<day_time(15,30):
            status("OUTSIDE_REGULAR_SESSION")
            time.sleep(30)
            continue
        try:
            targets=targets_for_session()
            folder=data/now.date().isoformat()
            folder.mkdir(mode=0o700,exist_ok=True)
            path=folder/"universe.json"
            saved=json.loads(path.read_text()) if path.exists() else {}
            requested={(s,e.isoformat()) for s,e in targets if e>=now.date()}
            cached={(s,e) for s,dates in saved.get("expiries",{}).items() for e in dates}
            if saved.get("day")!=now.date().isoformat() or requested!=cached:
                ban=exchange_file("fo_secban.csv")
                freeze=exchange_file("qtyfreeze.csv")
                spec=day_reference(now.date(),targets,ban,freeze)
                for content,key in ((ban,"ban_sha256"),(freeze,"freeze_sha256")):
                    evidence=folder/(spec[key]+".csv")
                    if not evidence.exists():
                        evidence.write_bytes(content)
                atomic(path,spec)
            status("STARTING_SHARED_ACCOUNT_FEED")
            subprocess.run([sys.executable,"-m","stream_prices","--universe",str(path),
                "--spool",str(data/(now.strftime("%Y%m%d")+".sqlite3")),
                "--snapshot","/run/desk-feed/latest.json","--facts","/run/desk-guards/verified.json"],check=True)
            status("SESSION_CHANGED_OR_ENDED")
        except (ValueError,KeyError,OSError,psycopg.Error,requests.RequestException,subprocess.CalledProcessError):
            status("AWAITING_CURRENT_SESSION_OR_EXCHANGE_REFERENCE")
        time.sleep(30)


if __name__=="__main__":
    main()
