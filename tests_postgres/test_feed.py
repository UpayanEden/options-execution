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


def test_two_sockets_cover_one_account_and_one_disconnect_invalidates_all():
    from datetime import timedelta
    from stream_prices import listen
    from engine_v2.simulated_session import START
    class Feed:
        contracts=dict.fromkeys(range(1,3398))
        end=START+timedelta(hours=1)
        def __init__(self): self.events=[]
        def connected(self,at): self.events.append("ready")
        def disconnected(self,at): self.events.append("offline")
        def ticks(self,data,at): self.events.append(tuple(data))
    class Socket:
        MODE_FULL="full"
        def subscribe(self,ids): self.ids=ids
        def set_mode(self,mode,ids): assert mode=="full" and self.ids==ids
        def connect(self,threaded=True): self.on_connect(self,None)
        def stop_retry(self): pass
        def close(self): pass
    first,other=Socket(),Socket()
    feed=Feed()
    def connect_second(ws):
        first.on_ticks(first,["partial"])
        ws.connect()
        ws.on_ticks(ws,["complete"])
        first.on_close(first,1006,"")
        ws.on_ticks(ws,["stale"])
        ws.on_noreconnect(ws)
    assert listen(first,feed,lambda:True,lambda:None,clock=lambda:START,
                  additional=[other],start_extra=connect_second)=="disconnected"
    assert first.ids+other.ids==list(feed.contracts)
    assert len(first.ids)==3000 and len(other.ids)==397
    assert feed.events==["ready",("complete",),"offline","offline"]


def test_recording_universe_checks_exact_expiry_and_all_required_sides():
    import pytest
    from stream_prices import recording_master
    spec=dict(day="2026-12-31",open="2026-12-31T09:15:00+05:30",close="2026-12-31T15:30:00+05:30",
              expiries={"DEMO":"2027-01-25"},freeze={"DEMO":500})
    spot=dict(tradingsymbol="DEMO",exchange="NSE",segment="NSE",instrument_type="EQ",instrument_token=1,
              lot_size=1,tick_size=.05)
    def option(side,token,expiry):
        return dict(name="DEMO",tradingsymbol="DEMO"+str(token),exchange="NFO",segment="NFO-OPT",
                    instrument_type=side,instrument_token=token,lot_size=10,tick_size=.05,expiry=expiry,strike=100)
    put=option("PE",2,"2027-01-25")
    call=option("CE",3,"2027-01-25")
    old=option("CE",4,"2026-12-29")
    assert len(recording_master(spec,[spot],[put,call,old])["contracts"])==3
    with pytest.raises(ValueError):
        recording_master(spec,[spot],[put,old])


def test_daily_recording_reference_rejects_wrong_day_or_missing_freeze():
    from datetime import date
    from market_service import day_reference
    import pytest
    day=date(2026,12,31)
    targets=[("DEMO",date(2027,1,25))]
    ban=b"Securities in Ban For Trade Date 31-DEC-2026:\n1,OTHER\n"
    freeze=b"S.No.,SYMBOL    ,VOL_FRZ_QTY    \n1,DEMO ,25\n"
    ref=day_reference(day,targets,ban,freeze)
    assert ref["freeze"]=={"DEMO":25} and ref["ban"]==["OTHER"]
    assert ref["expiries"]=={"DEMO":["2027-01-25"]}
    with pytest.raises(ValueError):
        day_reference(date(2027,1,1),targets,ban,freeze)
    with pytest.raises(ValueError):
        day_reference(day,[("OTHER",targets[0][1])],ban,freeze)
