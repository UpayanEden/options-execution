from pathlib import Path
import os
import sqlite3
import subprocess
import sys

import psycopg
import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"dashboard_v2"))
from migrate_workspace import MigrationBlocked, backup, import_backup


def synthetic_source(path):
    with sqlite3.connect(path) as db:
        db.executescript("""
        CREATE TABLE accounts(owner,client_id,credentials,token,valid_until,state,browser,deadline);
        INSERT INTO accounts VALUES('old','DEMO01',X'','',0,NULL,NULL,0);
        UPDATE accounts SET token=NULL;
        CREATE TABLE desk_fill(owner,client,exchange,oid,tid,instrument,ts,qty,price);
        INSERT INTO desk_fill VALUES('old','DEMO01','NFO','one','fill1','DEMO-PE','2026-01-05T09:45:00+05:30',-50,'12.35');
        INSERT INTO desk_fill VALUES('old','DEMO01','NFO','two','fill2','DEMO-PE','2026-01-05T10:00:00+05:30',50,'9.15');
        CREATE TABLE butterfly_paper(id,owner,client,symbol,expiry,body,width,units,credit,opened,closed,revision);
        INSERT INTO butterfly_paper VALUES('t1','old','DEMO01','DEMO','2026-01-27',10000,500,50,135,'2026-01-05',NULL,1);
        CREATE TABLE butterfly_mark(trade,revision,stamp,debit,kind);
        INSERT INTO butterfly_mark VALUES('t1',1,'2026-01-05',100,'Mark');
        """)


def test_conflicting_client_stops_before_any_writes(tmp_path):
    src=tmp_path/"conflict.sqlite"
    synthetic_source(src)
    with sqlite3.connect(src) as db:
        db.execute("INSERT INTO accounts SELECT 'second',client_id,credentials,token,valid_until,state,browser,deadline FROM accounts")
    with pytest.raises(MigrationBlocked,match="duplicate_accounts") as error:
        import_backup(src,os.environ["DESK_TEST_ADMIN"])
    assert "DEMO01" not in str(error.value)


def test_backup_restore_counts_financial_totals_and_sealed_memberships(tmp_path):
    from psycopg.conninfo import make_conninfo
    base=os.environ["DESK_TEST_ADMIN"]
    with psycopg.connect(base,autocommit=True) as db:
        db.execute("CREATE DATABASE migration_rehearsal")
        db.execute("CREATE DATABASE migration_restored")
    dsn=make_conninfo(base,dbname="migration_rehearsal")
    restored=make_conninfo(base,dbname="migration_restored")
    bins=Path(subprocess.check_output(["pg_config","--bindir"],text=True).strip())
    root=Path(__file__).resolve().parents[1]
    subprocess.run([bins/"psql","-X","-v","ON_ERROR_STOP=1",dsn,"-f",root/"dashboard_v2/migrations/001_accounts.sql"],check=True,stdout=subprocess.DEVNULL)
    src,snapshot,copy=(tmp_path/n for n in ["input.sqlite","backup.sqlite","restored.sqlite"])
    synthetic_source(src)
    backup(src,snapshot)
    backup(snapshot,copy)
    with sqlite3.connect(copy) as db:
        assert db.execute("SELECT count(*) FROM desk_fill").fetchone()==(2,)
    result=import_backup(snapshot,dsn)
    assert result["verified"] and result["rows"]==dict(accounts=1,desk_fill=2,butterfly_paper=1,butterfly_mark=1)
    assert import_backup(snapshot,dsn)==result
    archive=tmp_path/"rehearsal.dump"
    subprocess.run([bins/"pg_dump","-Fc","-f",archive,dsn],check=True)
    subprocess.run([bins/"pg_restore","--exit-on-error","-d",restored,archive],check=True)
    with psycopg.connect(restored) as db:
        assert db.execute("SELECT sum(-qty*price::numeric) FROM desk_v2.desk_fill").fetchone()[0]==160
        assert db.execute("SELECT count(*) FROM desk_v2.memberships").fetchone()==(0,)
