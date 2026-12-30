import os
from uuid import uuid4
import psycopg
from psycopg.conninfo import make_conninfo
from test_trading import setup_gateway
from test_accounts import browser,account


def test_feed_session_generation_and_principal_enforcement(tmp_path):
    gw,_,instance=setup_gateway(tmp_path)
    from psycopg import sql
    role="feed_"+uuid4().hex
    dsn=make_conninfo(gw.dsn,user=role)
    with psycopg.connect(gw.dsn) as db:
        db.execute(sql.SQL("CREATE USER {};").format(sql.Identifier(role)))
        db.execute(sql.SQL("GRANT desk_feed TO {}").format(sql.Identifier(role)))
        db.execute("UPDATE desk_v2.accounts SET token=%s,generation=3,valid_until=extract(epoch FROM now())::bigint+1200 WHERE client_id=%s",
                   (os.urandom(32),gw.client))
        db.execute("INSERT INTO desk_v2.memberships(client_id,subject,role) VALUES(%s,'demo/a','full')",(gw.client,))
    with psycopg.connect(dsn) as reader:
        assert reader.execute("SELECT generation FROM desk_v2.feed_session()").fetchone() is None
    with psycopg.connect(gw.dsn) as db:
        db.execute("INSERT INTO desk_v2.feed_principals VALUES(%s,%s)",(role,gw.client))
    with psycopg.connect(dsn) as reader:
        assert reader.execute("SELECT generation FROM desk_v2.feed_session()").fetchone()==(3,)
        assert not reader.execute("SELECT desk_v2.reject_feed_session(2)").fetchone()[0]
        assert reader.execute("SELECT desk_v2.reject_feed_session(3)").fetchone()[0]
        assert reader.execute("SELECT generation FROM desk_v2.feed_session()").fetchone() is None
    import pytest
    from test_trading import ENTRY
    with pytest.raises(ValueError, match="expired"):
        gw.plan(instance,"after-rejection","enter","DEMO",ENTRY)
    with psycopg.connect(gw.dsn) as db:
        assert db.execute("SELECT count(*) FROM desk_v2.member_notifications WHERE client_id=%s",(gw.client,)).fetchone()[0]==1


def test_socket_callbacks_subscribe_market_only_and_pause_on_rejection(tmp_path):
    import sys,json
    from pathlib import Path
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"dashboard_v2"))
    from stream_prices import listen
    from engine_v2.simulated_session import simulated_day,START
    from engine_v2.core.market_data.bridge import SharedFeed
    master=next(simulated_day())
    for i,c in enumerate(master["contracts"],1):
        c["feed_id"]=str(i)
    class FakeTicker:
        MODE_FULL="full"
        def subscribe(self,keys):
            assert keys==[1,2,3]
        def set_mode(self,mode,keys):
            assert mode=="full"
        def connect(self,threaded):
            self.on_connect(self,None)
            self.on_ticks(self,[dict(instrument_token=1,last_price=100,exchange_timestamp=START)])
            self.on_error(self,403,"")
        def stop_retry(self): pass
        def close(self): pass
    stream=SharedFeed(master,tmp_path/"obs",tmp_path/"latest",lambda:{})
    invalid=[]
    try:
        assert listen(FakeTicker(),stream,lambda:True,lambda:invalid.append(True),clock=lambda:START)=="session rejected"
        assert invalid and json.loads((tmp_path/"latest").read_text())["symbols"]=={}
    finally:
        stream.close()
