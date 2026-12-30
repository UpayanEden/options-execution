"""Offline SQLite-to-PostgreSQL import into a new Strategy Desk schema.

The CLI takes an existing consistent backup or creates a new one without opening
the original for writing. Reports contain no raw client or broker identities.
"""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb

DATASETS = {
    "accounts": ("client_id","credentials","token","valid_until"),
    "strategy_seed": ("client",),
    "strategy_universe_seed": ("client","strategy"),
    "strategy_stock": ("client","strategy","symbol","enabled","params","version"),
    "desk_fill": ("client","exchange","oid","tid","instrument","ts","qty","price"),
    "desk_assignment": ("client","oid","strategy","position","underlying","manual"),
    "desk_sync": ("client","updated","problem"),
    "desk_order": ("client","oid","day","stamp","status","data"),
    "desk_monitor": ("client","data","asof","problem"),
    "butterfly_paper": ("id","client","symbol","expiry","body","width","units","credit","opened","closed","revision"),
    "butterfly_mark": ("trade","revision","stamp","debit","kind"),
    "runner_session_pending": ("client_id",),
}


class MigrationBlocked(ValueError):
    pass


def readonly(path):
    return sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)


def backup(source, target):
    with closing(readonly(source)) as original:
        fd=os.open(target,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
        os.close(fd)
        with closing(sqlite3.connect(target)) as copy:
            original.backup(copy)
            if copy.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise MigrationBlocked("Backup integrity check failed")


def digest_file(path):
    h=hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda:stream.read(1024*1024),b""):
            h.update(block)
    return h.hexdigest()


def inventory(src):
    present={r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
    if "accounts" not in present or present - DATASETS.keys():
        raise MigrationBlocked("Unrecognized source schema. Review it before import.")
    owners=defaultdict(set)
    for owner,client in src.execute("SELECT owner,client_id FROM accounts ORDER BY client_id,owner"):
        owners[client].add(owner)
    duplicates=[dict(reference=f"account-{i}",workspaces=len(key)) for i,key in enumerate(owners.values(),1) if len(key)>1]
    if duplicates:
        raise MigrationBlocked(json.dumps({"duplicate_accounts":duplicates}))
    for name,columns in DATASETS.items():
        if name not in present:
            continue
        expected=set(columns)
        if name!="butterfly_mark":
            expected.add("owner")
        if name=="accounts":
            expected.update(("state","browser","deadline"))
        schema={r[1] for r in src.execute(f'PRAGMA table_info("{name}")')}
        if schema != expected:
            raise MigrationBlocked(f"Unexpected columns in {name}")
        if "owner" in expected and name!="accounts":
            key="client_id" if "client_id" in columns else "client"
            for owner,client in src.execute(f'SELECT DISTINCT owner,"{key}" FROM "{name}"'):
                if owner not in owners.get(client,set()):
                    raise MigrationBlocked(f"Orphaned account scope in {name}")
    return present


def add_totals(totals, name, row, tickets):
    if name=="desk_fill":
        key=(row["client"],"fills",row["exchange"],row["instrument"],row["ts"][:10])
        totals[(*key,"units")]+=row["qty"]
        totals[(*key,"cash")]-=row["qty"]*Decimal(str(row["price"]))
    elif name=="butterfly_paper":
        tickets[row["id"]]=(row["client"],row["symbol"],row["units"],row["credit"])
        totals[(row["client"],"paper","contracts")]+=row["units"]
        totals[(row["client"],"paper","entry_paise")]+=row["units"]*row["credit"]
    elif name=="butterfly_mark":
        if row["trade"] not in tickets:
            raise MigrationBlocked("Orphaned paper mark")
        client,symbol,units,credit=tickets[row["trade"]]
        totals[(client,"paper",symbol,row["stamp"][:10],"marked_paise")]+=units*(credit-row["debit"])


def payload_hash(values):
    canonical=[{"bytes":bytes(v).hex()} if isinstance(v,(bytes,memoryview)) else v for v in values]
    return hashlib.sha256(json.dumps(canonical,separators=(",",":"),ensure_ascii=False).encode()).digest()


def import_backup(path, dsn):
    fingerprint=digest_file(path)
    with closing(readonly(path)) as src, psycopg.connect(dsn) as dst:
        src.row_factory=sqlite3.Row
        present=inventory(src)
        dst.execute("SET LOCAL search_path=desk_v2,pg_catalog")
        dst.execute("SELECT pg_advisory_xact_lock(829004201)")
        previous=dst.execute("SELECT summary FROM migration_batches WHERE source_sha=%s",(fingerprint,)).fetchone()
        if previous:
            return previous[0]
        if dst.execute("SELECT EXISTS(SELECT FROM accounts)").fetchone()[0]:
            raise MigrationBlocked("Target contains account data. Import requires an empty target.")
        counts={}
        source_totals,target_totals=Counter(),Counter()
        source_tickets,target_tickets={},{}
        for table,fields in DATASETS.items():
            if table not in present:
                continue
            columns=sql.SQL(",").join(map(sql.Identifier,fields))
            name=sql.Identifier(table)
            insert_columns=fields if table=="butterfly_mark" else ("owner",*fields)
            insert=sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(name,sql.SQL(",").join(map(sql.Identifier,insert_columns)),
                            sql.SQL(",").join(sql.Placeholder() for _ in insert_columns))
            hashes=Counter()
            count=0
            for source in src.execute(f'SELECT * FROM "{table}"'):
                values=tuple(source[f] for f in fields)
                add_totals(source_totals,table,source,source_tickets)
                dst.execute(insert,values if table=="butterfly_mark" else ("account",*values))
                hashes[payload_hash(values)]+=1
                count+=1
            with dst.cursor(name="verify_"+table) as cursor:
                cursor.execute(sql.SQL("SELECT {} FROM {}").format(columns,name))
                for values in cursor:
                    hashes[payload_hash(values)]-=1
                    add_totals(target_totals,table,dict(zip(fields,values)),target_tickets)
            if any(hashes.values()):
                raise MigrationBlocked(f"Row content mismatch for {table}")
            counts[table]=count
        if source_totals!=target_totals:
            raise MigrationBlocked("Financial totals differ")
        result=dict(rows=counts,matched_total_groups=len(source_totals),verified=True,
                    memberships_granted=0)
        dst.execute("INSERT INTO migration_batches(source_sha,summary) VALUES (%s,%s)",(fingerprint,Jsonb(result)))
        return result


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source",type=Path)
    parser.add_argument("backup",type=Path,help="New private SQLite backup file")
    parser.add_argument("--apply",action="store_true")
    args=parser.parse_args()
    try:
        backup(args.source,args.backup)
        if args.apply:
            print(json.dumps(import_backup(args.backup,os.environ["DESK_MIGRATION_URL"]),sort_keys=True))
        else:
            with closing(readonly(args.backup)) as db:
                tables=inventory(db)
                print(json.dumps({"reviewed_tables":sorted(tables),"applied":False}))
    except MigrationBlocked as exc:
        parser.exit(1,str(exc)+"\n")
    except (psycopg.Error, sqlite3.Error, OSError, KeyError, ArithmeticError,ValueError) as exc:
        parser.exit(1,f"Import stopped ({type(exc).__name__}). Backup and source retained.\n")


if __name__=="__main__":
    main()
