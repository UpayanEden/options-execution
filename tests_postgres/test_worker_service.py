import os
from uuid import uuid4

import psycopg
import pytest


def test_standby_login_can_read_counts_only_for_its_account():
    dsn = os.environ["DESK_TEST_ADMIN"]
    first, second = ("DEMO" + uuid4().hex[:8] for _ in range(2))
    with psycopg.connect(dsn) as db:
        db.execute("CREATE ROLE demo_standby LOGIN")
        db.execute("GRANT desk_worker_monitor TO demo_standby")
        for client in (first, second):
            db.execute("INSERT INTO desk_v2.accounts(client_id, credentials) VALUES (%s,%s)", (client,b''))
        db.execute("INSERT INTO desk_v2.worker_monitors VALUES ('demo_standby',%s)", (first,))
        db.execute("INSERT INTO desk_v2.instances(id,client_id,strategy) VALUES (%s,%s,'iron_condor')", (uuid4(),second))
    with psycopg.connect(dsn, user="demo_standby", autocommit=True) as db:
        db.execute("SELECT set_config('desk.gateway_account',%s,false)", (second,))
        assert db.execute("SELECT * FROM desk_v2.worker_standby()").fetchone() == ("paper",0,0,0)
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            db.execute("SELECT credentials FROM desk_v2.accounts")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            db.execute("SET ROLE desk_gateway")


def test_bound_worker_cannot_select_another_accounts_session_or_inventory(tmp_path):
    from psycopg.conninfo import make_conninfo
    from engine_v2.core.orders.store import account_session
    from test_trading import setup_gateway
    gw, _, _ = setup_gateway(tmp_path)
    other = "DEMO" + uuid4().hex[:8]
    with psycopg.connect(gw.dsn) as admin:
        admin.execute("CREATE ROLE demo_bound LOGIN")
        admin.execute("GRANT desk_bound_worker TO demo_bound")
        admin.execute("INSERT INTO desk_v2.execution_principals VALUES ('demo_bound',%s)", (gw.client,))
        admin.execute("INSERT INTO desk_v2.accounts(client_id,credentials) VALUES (%s,%s)", (other,b''))
    dsn = make_conninfo(gw.dsn, user="demo_bound")
    with account_session(dsn, other) as db:
        assert not db.execute("SELECT credentials FROM accounts").fetchall()
        assert not db.execute("SELECT * FROM instances").fetchall()
    with account_session(dsn, gw.client) as db:
        assert db.execute("SELECT worker_account() AS account").fetchone()["account"] == gw.client
        assert not db.execute("SELECT * FROM execution_connection()").fetchall()


def test_kite_supervisor_startup_as_dedicated_login_without_dispatch(tmp_path):
    import json
    from pathlib import Path
    import subprocess
    import sys
    import time
    from psycopg.conninfo import make_conninfo
    from test_trading import setup_gateway
    from psycopg import sql
    gw, _, _ = setup_gateway(tmp_path)
    role = "demo_super_" + uuid4().hex[:12]
    status = tmp_path/"status"
    with psycopg.connect(gw.dsn) as db:
        ident = sql.Identifier(role)
        db.execute(sql.SQL("CREATE ROLE {} LOGIN").format(ident))
        db.execute(sql.SQL("GRANT desk_bound_worker TO {}").format(ident))
        db.execute("INSERT INTO desk_v2.execution_principals VALUES (%s,%s)", (role,gw.client))
    proc = subprocess.Popen([sys.executable,"-m","engine_v2.run_instances","--kite-worker","--feed",
                             str(tmp_path/"quotes"),"--paper-book",str(tmp_path/"paper"),"--status-file",str(status)],
                            env=dict(os.environ, DESK_GATEWAY_URL=make_conninfo(gw.dsn,user=role)))
    try:
        cutoff = time.monotonic()+8
        while not status.exists() and proc.poll() is None and time.monotonic()<cutoff:
            time.sleep(.05)
        assert proc.poll() is None
        actual = json.loads(status.read_text())
        assert actual["transport"]=="kite" and actual["desired"]==actual["running"]==0
        assert actual["live_dispatch_enabled"] is False
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def test_cutover_match_uses_post_fence_journal_times_and_rejects_open_orders_or_missing_quantity(tmp_path):
    from psycopg.conninfo import make_conninfo
    from psycopg import sql
    from engine_v2.core.orders.store import account_session
    from test_trading import setup_gateway
    gw, _, _ = setup_gateway(tmp_path)
    role="demo_journal_"+uuid4().hex[:12]
    with psycopg.connect(gw.dsn) as db:
        db.execute(sql.SQL("CREATE ROLE {} LOGIN").format(sql.Identifier(role)))
        db.execute(sql.SQL("GRANT desk_bound_worker TO {}").format(sql.Identifier(role)))
        db.execute("INSERT INTO desk_v2.execution_principals VALUES (%s,%s)",(role,gw.client))
        db.execute("""UPDATE desk_v2.accounts SET token=%s,app_ref='demo',generation=1,renewed_at=now()-interval '5 minutes',
            valid_until=extract(epoch FROM now())::bigint+3600 WHERE client_id=%s""",(os.urandom(32),gw.client))
        db.execute("INSERT INTO desk_v2.mode_settings(client_id,ip_checked,v1_fenced) VALUES (%s,now(),now()-interval '4 minutes')",(gw.client,))
        db.execute("""INSERT INTO desk_v2.desk_monitor VALUES('account',%s,'{"positions":[]}',(now()-interval '10 seconds')::text,'')""",(gw.client,))
        db.execute("INSERT INTO desk_v2.desk_sync VALUES('account',%s,(now()-interval '15 seconds')::text,'')",(gw.client,))
    dsn=make_conninfo(gw.dsn,user=role)
    def observed():
        with account_session(dsn,gw.client) as db:
            return db.execute("SELECT observe_flat_cutover() AS ok").fetchone()["ok"]
    assert observed()
    with psycopg.connect(gw.dsn) as db:
        assert db.execute("""SELECT m.matched=j.updated::timestamptz FROM desk_v2.mode_settings m JOIN desk_v2.desk_sync j
             ON j.client=m.client_id WHERE client_id=%s""",(gw.client,)).fetchone()[0]
        db.execute("""INSERT INTO desk_v2.desk_order(owner,client,oid,day,status) VALUES('account',%s,'DEMOORDER',
             (now() AT TIME ZONE 'Asia/Kolkata')::date::text,'OPEN')""",(gw.client,))
    assert not observed()
    with psycopg.connect(gw.dsn) as db:
        db.execute("UPDATE desk_v2.desk_order SET status='COMPLETE' WHERE client=%s",(gw.client,))
        db.execute("""UPDATE desk_v2.desk_monitor SET data='{"positions":[{}]}' WHERE client=%s""",(gw.client,))
    assert not observed()
    with psycopg.connect(gw.dsn) as db:
        db.execute("""UPDATE desk_v2.desk_monitor SET data='{"positions":[]}',asof=(now()-interval '5 minutes')::text WHERE client=%s""",(gw.client,))
    assert not observed()
