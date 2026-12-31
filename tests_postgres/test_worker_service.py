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
