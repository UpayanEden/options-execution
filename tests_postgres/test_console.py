import os
from uuid import uuid4
import psycopg
from test_accounts import account,browser,form


def test_console_mode_controls_permissions_and_conflicts(browser,account):
    owner,viewer=browser("a"),browser("r")
    path=f"/desk/{account}/mode"
    assert viewer.post(path,data=form(viewer,target="paper",revision="0")).status_code==403
    assert owner.post(path,data={"target":"paper","revision":"0"}).status_code==403
    assert owner.post(path,data=form(owner,target="live",revision="0")).status_code==409
    assert owner.post(path,data=form(owner,target="paper",revision="0")).status_code==303
    assert owner.post(path,data=form(owner,target="paper",revision="0")).status_code==409
    assert owner.get(f"/desk/{account}/runners").status_code==200
    assert b"Paper" in owner.get(f"/?account={account}").data
    assert b"Manual paper" in owner.get(f"/desk/{account}/butterfly").data


def test_mode_check_lists_each_missing_prerequisite(browser,account):
    c=browser("a")
    page=c.get(f"/desk/{account}/go-live")
    for message in (b"Server",b"static IP",b"V1",b"session",b"loss limit",b"reconciliation",b"paper days"):
        assert message in page.data


def test_runner_settings_are_revision_checked_and_shared(browser,account):
    c=browser("a")
    url=f"/desk/{account}/instance"
    data=dict(action="create",strategy="iron_condor",symbols="DEMO",settings='{"wing_points":"5"}')
    assert c.post(url,data=form(c,**data)).status_code==303
    with psycopg.connect(os.environ["DESK_TEST_ADMIN"]) as db:
        key=db.execute("SELECT id FROM desk_v2.instances WHERE client_id=%s",(account,)).fetchone()[0]
    payload=dict(action="save",instance=str(key),revision="1",symbols="DEMO,DEMO2",settings='{}')
    assert c.post(url,data=form(c,**payload)).status_code==303
    assert c.post(url,data=form(c,**payload)).status_code==409
    assert b"DEMO2" in c.get(f"/desk/{account}/iron-condor").data


def test_server_live_gate_does_not_move_open_paper_positions(tmp_path):
    from test_trading import setup_gateway,enter,SHIFT,ENTRY
    from engine_v2.core.orders.gateway import TradingDisabled
    import pytest
    gw,broker,inst=setup_gateway(tmp_path)
    position=enter(gw,inst)
    with psycopg.connect(gw.dsn) as db:
        db.execute("UPDATE desk_v2.accounts SET mode='live' WHERE client_id=%s",(gw.client,))
        db.execute("UPDATE desk_v2.instances SET approved_live=true WHERE id=%s",(inst,))
    shift=gw.plan(inst,"managed","adjust","DEMO",SHIFT,position=position)
    assert gw.drain(shift.id)=="DONE" and gw.position(position)["mode"]=="paper"
    with pytest.raises(TradingDisabled):
        gw.plan(inst,"denied","enter","DEMO",ENTRY)
    assert len(broker.order_book())==8


def test_verified_admission_requires_two_different_members_and_notifies_other(browser,account):
    """Exercise the database approval layer in a synthetic account. The server gate stays off."""
    from datetime import datetime,timezone,timedelta
    from test_trading import market,D
    from engine_v2.core.orders.gateway import AccountGateway
    from engine_v2.core.broker.paper import PaperBroker
    from engine_v2.core.orders.plan import Instrument,Leg
    from tempfile import TemporaryDirectory
    from pathlib import Path
    dsn=os.environ["DESK_TEST_ADMIN"]
    inst=uuid4()
    def vote(actor,rev,mode="live"):
        with psycopg.connect(dsn) as db:
            db.execute("SET LOCAL ROLE desk_runtime")
            db.execute("SELECT set_config('desk.subject',%s,true)",(actor,))
            return db.execute("SELECT desk_v2.set_mode(%s,%s,%s,%s)",(account,mode,rev,[inst])).fetchone()[0]
    with psycopg.connect(dsn) as db:
        db.execute("INSERT INTO desk_v2.memberships(client_id,subject,role) VALUES(%s,'demo/b','full')",(account,))
        db.execute("INSERT INTO desk_v2.mode_settings(client_id,two_members,min_paper_days) VALUES(%s,true,1)",(account,))
        db.execute("INSERT INTO desk_v2.instances(id,client_id,strategy,enabled) VALUES(%s,%s,'iron_condor',true)",(inst,account))
    assert vote("demo/a",0)=="blocked"
    with psycopg.connect(dsn) as db:
        db.execute("INSERT INTO desk_v2.account_limits VALUES(%s,1000,100000,5)",(account,))
        db.execute("UPDATE desk_v2.accounts SET token=decode(repeat('00',64),'hex'),renewed_at=now(),valid_until=extract(epoch FROM now())::bigint+1200 WHERE client_id=%s",(account,))
        db.execute("UPDATE desk_v2.mode_settings SET ip_checked=now(),v1_fenced=now(),matched=now() WHERE client_id=%s",(account,))
    assert vote("demo/a",0)=="blocked"  # Missing paper history.
    from test_trading import ENTRY,AT
    with TemporaryDirectory() as tmp:
        gw=AccountGateway(dsn,account,PaperBroker(Path(tmp)/"orders",market()),clock=lambda:AT)
        group=gw.plan(inst,"proof","enter","DEMO",ENTRY)
        assert gw.drain(group.id)=="DONE"
    assert vote("demo/a",0)=="pending"
    assert vote("demo/a",1)=="blocked"
    assert vote("demo/b",1)=="saved"
    assert vote("demo/a",2,"paper")=="saved"
    with psycopg.connect(dsn) as db:
        state=db.execute("SELECT mode FROM desk_v2.accounts WHERE client_id=%s",(account,)).fetchone()[0]
        notices=db.execute("SELECT count(*) FROM desk_v2.member_notifications WHERE client_id=%s",(account,)).fetchone()[0]
    assert state=="paper" and notices>=2


def test_full_member_can_waive_paper_days_without_enabling_live(browser, account):
    owner, viewer = browser("a"), browser("r")
    url = f"/desk/{account}/limits"
    values = dict(loss="100", capital="1000", max_open="1", paper_days="0", revision="0")
    assert viewer.post(url, data=form(viewer, **values)).status_code == 403
    assert owner.post(url, data=form(owner, **values)).status_code == 303
    assert owner.post(url, data=form(owner, **values)).status_code == 409
    values.update(paper_days="-1", revision="1")
    assert owner.post(url, data=form(owner, **values)).status_code == 409
    with psycopg.connect(os.environ["DESK_TEST_ADMIN"]) as db:
        assert db.execute("""SELECT a.mode,m.min_paper_days,m.v1_fenced,m.matched
            FROM desk_v2.accounts a JOIN desk_v2.mode_settings m USING(client_id)
            WHERE client_id=%s""", (account,)).fetchone() == ("paper", 0, None, None)
    assert owner.post(f"/desk/{account}/mode", data=form(owner, target="live", confirm="yes",
                                                         revision="1")).status_code == 409


def test_explicit_daily_loss_waiver_retains_other_controls(browser, account):
    owner, viewer = browser("a"), browser("r")
    url = f"/desk/{account}/limits"
    base = dict(capital="123456", max_open="50", paper_days="0", revision="0")
    assert owner.post(url, data=form(owner, **base)).status_code == 400
    data = dict(base, no_daily_loss="yes")
    assert viewer.post(url, data=form(viewer, **data)).status_code == 403
    assert owner.post(url, data=form(owner, **data)).status_code == 303
    assert owner.post(url, data=form(owner, **data)).status_code == 409
    assert b"No daily loss limit" in viewer.get(f"/desk/{account}/positions").data
    with psycopg.connect(os.environ["DESK_TEST_ADMIN"]) as db:
        assert db.execute("""SELECT daily_loss,daily_loss_disabled,capital,max_open FROM desk_v2.account_limits
                             WHERE client_id=%s""",(account,)).fetchone() == (None, True, 123456, 50)
    assert owner.post(f"/desk/{account}/mode", data=form(owner,target="live",confirm="yes",revision="1")).status_code==409
    assert owner.post(url, data=form(owner, **dict(base, revision="1",loss="2500"))).status_code==303
    with psycopg.connect(os.environ["DESK_TEST_ADMIN"]) as db:
        assert db.execute("SELECT daily_loss,daily_loss_disabled FROM desk_v2.account_limits WHERE client_id=%s",
                          (account,)).fetchone()==(2500,False)


def test_broker_margin_ceiling_requires_explicit_choice(browser, account):
    owner = browser("a")
    path = f"/desk/{account}/limits"
    base = dict(no_daily_loss="yes", max_open="50", paper_days="0", revision="0")
    assert owner.post(path, data=form(owner, **base)).status_code == 400
    assert owner.post(path, data=form(owner, broker_capital="yes", **base)).status_code == 303
    with psycopg.connect(os.environ["DESK_TEST_ADMIN"]) as db:
        assert db.execute("""SELECT capital,broker_capital,daily_loss_disabled,max_open FROM desk_v2.account_limits
                             WHERE client_id=%s""", (account,)).fetchone() == (None, True, True, 50)


def test_positions_show_reviewed_partial_leg_without_assuming_unknown_fills(browser, account):
    from psycopg.types.json import Jsonb
    owner = browser("a")
    instance, position, group = uuid4(), uuid4(), uuid4()
    with psycopg.connect(os.environ["DESK_TEST_ADMIN"]) as db:
        db.execute("SET LOCAL search_path=desk_v2,pg_catalog")
        db.execute("INSERT INTO instances(id,client_id,strategy) VALUES(%s,%s,'iron_condor')",(instance,account))
        db.execute("""INSERT INTO trade_positions(id,client_id,instance_id,symbol,mode,state,opened,reviewed_rev)
                      VALUES(%s,%s,%s,'DEMO','live','NEEDS_RECON',now(),0)""",(position,account,instance))
        db.execute("""INSERT INTO order_groups VALUES(%s,%s,%s,%s,'demo-entry','{}','enter','NEEDS_RECON',now(),1)""",
                   (group,account,position,instance))
        for seq,state in enumerate(["FILLED","NOT_SENT"]):
            spec={"contract":{"key":f"DEMO-LEG-{seq}"},"units":100,"limit":"4"}
            db.execute("INSERT INTO order_steps VALUES(%s,%s,%s,%s,%s,%s,NULL)",
                       (account,group,seq,f"D{seq}",Jsonb(spec),state))
        db.execute("""INSERT INTO executions VALUES(%s,'live','demo-order','demo-fill','D0',%s,'DEMO-LEG-0',100,3.75,NULL,0,now())""",(account,position))
        db.execute("""INSERT INTO gateway_events(client_id,position_id,at_time,kind,detail)
                      VALUES(%s,%s,now(),'PARTIAL_ENTRY_REVIEW','Synthetic broker match')""",(account,position))
    assert owner.get(f"/desk/{account}/desk").status_code == 200
    html=owner.get("/desk/positions").get_data(as_text=True)
    for detail in ["Open position legs", "Partial entry reviewed", "DEMO-LEG-0", "₹3.75", "Not Sent"]:
        assert detail in html
    assert browser("c").get(f"/desk/{account}/positions").status_code==404


def test_reviewed_retry_requires_full_membership_csrf_and_live_server(browser,account):
    member,viewer=browser("a"),browser("r")
    path=f"/desk/{account}/reviewed-entry/{uuid4()}"
    assert viewer.post(path,data=form(viewer,action="cancel")).status_code==403
    assert member.post(path,data={"action":"arm"}).status_code==403
    assert member.post(path,data=form(member,action="arm",credit_floor="42000",units="600")).status_code==409
    assert member.post(path,data=form(member,action="cancel")).status_code==409
