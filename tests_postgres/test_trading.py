import multiprocessing
import os
import sqlite3
from datetime import datetime,timezone
from decimal import Decimal
from uuid import uuid4

import psycopg
import pytest

from engine_v2.core.broker.paper import PaperBroker, MarketSnapshot
from engine_v2.core.orders.gateway import AccountGateway, TradingDisabled
from engine_v2.core.orders.plan import Leg, Instrument

AT=datetime(2026,1,5,4,0,tzinfo=timezone.utc)
D=Decimal


def contract(name,strike,kind):
    return Instrument(name,"DEMO",kind,"2026-01-27",D(strike),5,10,D("0.05"))


P80,P90,P85=contract("P80","80","PE"),contract("P90","90","PE"),contract("P85","85","PE")
P75,C110,C120=contract("P75","75","PE"),contract("C110","110","CE"),contract("C120","120","CE")
ENTRY=[Leg(P80,5,D("2")),Leg(C120,5,D("2")),Leg(P90,-5,D("4")),Leg(C110,-5,D("4"))]
SHIFT=[Leg(P90,5,D("6")),Leg(P75,5,D("2")),Leg(P80,-5,D("1")),Leg(P85,-5,D("4"))]


def market(prices=None):
    levels={c.key:(D("1"),D("2"),50,50) for c in (P80,P75,C120)}
    levels.update({c.key:(D("4"),D("6"),50,50) for c in (P90,P85,C110)})
    levels.update(prices or {})
    return MarketSnapshot(AT,levels,D("100000"),D("5000"))


def setup_gateway(tmp_path):
    dsn=os.environ["DESK_TEST_ADMIN"]
    client="DEMO"+uuid4().hex[:8].upper()
    inst=uuid4()
    with psycopg.connect(dsn) as db:
        db.execute("INSERT INTO desk_v2.accounts(client_id,credentials) VALUES (%s,%s)",(client,b""))
        db.execute("INSERT INTO desk_v2.account_limits VALUES (%s,10000,20000,3)",(client,))
        db.execute("INSERT INTO desk_v2.instances(id,client_id,strategy) VALUES (%s,%s,'iron_condor')",(inst,client))
    paper=PaperBroker(tmp_path/"paper.db",market())
    return AccountGateway(dsn,client,paper,clock=lambda:AT),paper,inst


def enter(gateway, inst):
    g=gateway.plan(inst,"entry1","enter","DEMO",ENTRY)
    gateway.drain(g.id)
    assert gateway.position(g.position)["state"]=="OPEN"
    return g.position


@pytest.mark.parametrize("boundary",["ready","sending","accepted","applied"])
@pytest.mark.parametrize("leg",range(4))
def test_process_death_during_each_shift_step(tmp_path,boundary,leg):
    gateway,broker,inst=setup_gateway(tmp_path)
    position=enter(gateway,inst)
    group=gateway.plan(inst,"shift1","adjust","DEMO",SHIFT,position=position)
    def run():
        def crash(at,i):
            if (at,i)==(boundary,leg):
                os._exit(57)
        gateway.drain(group.id,checkpoint=crash)
    proc=multiprocessing.get_context("fork").Process(target=run)
    proc.start()
    proc.join(15)
    assert proc.exitcode==57
    restarted=AccountGateway(gateway.dsn,gateway.client,broker,clock=lambda:AT)
    restarted.drain(group.id)
    state=restarted.position(position)["state"]
    orders=broker.order_book()
    assert len(orders)==len({o["tag"] for o in orders})
    if boundary=="sending":
        assert state=="NEEDS_RECON" and len(orders)==4+leg
    else:
        assert state=="OPEN" and len(orders)==8
        assert restarted.inventory(position)=={"P75":5,"P85":-5,"C110":-5,"C120":5}
    assert restarted.plan(inst,"shift1","adjust","DEMO",SHIFT,position=position).id==group.id
    assert restarted.reconcile()=={}


def test_partial_fill_blocks_entries_and_keeps_reviewed_exit(tmp_path):
    gateway,broker,inst=setup_gateway(tmp_path)
    broker.market=market({"P80":(D("1"),D("2"),50,5)})
    plan=gateway.plan(inst,"partial","enter","DEMO",[Leg(x.contract,2*x.units,x.limit) for x in ENTRY])
    gateway.drain(plan.id)
    assert gateway.position(plan.position)["state"]=="NEEDS_RECON"
    assert gateway.inventory(plan.position)=={"P80":5}
    with pytest.raises(ValueError):
        gateway.plan(inst,"again","enter","DEMO",ENTRY)
    with pytest.raises(ValueError):
        gateway.plan(inst,"close","exit","DEMO",[Leg(P80,-5,D("1"))],position=plan.position)
    gateway.review_exit(plan.position,"operator approved residual close")
    broker.market=market()
    close=gateway.plan(inst,"close-reviewed","exit","DEMO",[Leg(P80,-5,D("1"))],position=plan.position)
    gateway.drain(close.id)
    assert gateway.position(plan.position)["state"]=="CLOSED"


def test_live_block_conflict_and_unprotected_short(tmp_path):
    gateway,broker,inst=setup_gateway(tmp_path)
    with pytest.raises(TradingDisabled):
        gateway.plan(inst,"no-live","enter","DEMO",ENTRY,mode="live")
    with pytest.raises(ValueError):
        gateway.plan(inst,"naked","enter","DEMO",[Leg(P90,-5,D("4"))])
    gateway.plan(inst,"entry","enter","DEMO",ENTRY)
    with pytest.raises(ValueError):
        gateway.plan(inst,"entry","enter","DEMO",[Leg(P80,5,D("2"))])
    assert not broker.order_book()


def test_paper_book_is_scoped_to_one_account(tmp_path):
    gw,broker,_=setup_gateway(tmp_path)
    with pytest.raises(ValueError,match="another account"):
        AccountGateway(gw.dsn,"DEMO02",broker)


@pytest.mark.parametrize("after_submission",[True,False])
def test_timeout_recovers_only_with_broker_evidence(tmp_path,monkeypatch,after_submission):
    gw,broker,inst=setup_gateway(tmp_path)
    place=broker.place_order
    attempts=[]
    def timeout(tag,spec,at):
        attempts.append(tag)
        if after_submission:
            place(tag,spec,at)
        raise TimeoutError
    monkeypatch.setattr(broker,"place_order",timeout)
    group=gw.plan(inst,"timeout","enter","DEMO",ENTRY)
    assert gw.drain(group.id)==("DONE" if after_submission else "NEEDS_RECON")
    gw.drain(group.id)
    assert len(attempts)==len(set(attempts))==(4 if after_submission else 1)


def test_rejected_order_blocks_queued_entries(tmp_path):
    gw,broker,inst=setup_gateway(tmp_path)
    first=gw.plan(inst,"order1","enter","DEMO",ENTRY)
    second=gw.plan(inst,"order2","enter","DEMO",ENTRY)
    broker.market=market({"P80":(D(2),D(3),50,50)})
    assert gw.drain(first.id)=="NEEDS_RECON"
    assert gw.drain(second.id)=="NEEDS_RECON"
    assert len(broker.order_book())==1


def test_combined_instance_net_and_mismatch(tmp_path,monkeypatch):
    gw,broker,inst=setup_gateway(tmp_path)
    enter(gw,inst)
    other=uuid4()
    with psycopg.connect(gw.dsn) as db:
        db.execute("INSERT INTO desk_v2.instances(id,client_id,strategy) VALUES (%s,%s,'iron_condor')",(other,gw.client))
    second=enter(gw,other)
    assert broker.positions()["P80"]==10 and gw.reconcile()=={}
    positions=broker.positions()
    positions["P80"]=5
    monkeypatch.setattr(broker,"positions",lambda:positions)
    assert gw.reconcile()=={"P80":(10,5)}
    assert gw.position(second)["state"]=="NEEDS_RECON"


def test_budget_boundaries(tmp_path):
    from datetime import timedelta
    from engine_v2.core.orders.store import reserve
    gw,_,_=setup_gateway(tmp_path)
    with gw._session() as db, db.transaction():
        for kind,cap in (("quote",1),("historical",3),("other",10),("order",10)):
            assert all(reserve(db,gw.client,kind,AT) for _ in range(cap))
            assert not reserve(db,gw.client,kind,AT)
            assert reserve(db,gw.client,kind,AT+timedelta(seconds=1))
        db.execute("INSERT INTO request_budget SELECT %s,'order',%s FROM generate_series(1,389)",(gw.client,AT))
        assert not reserve(db,gw.client,"order",AT+timedelta(seconds=2))
        db.execute("INSERT INTO request_budget SELECT %s,'order',%s FROM generate_series(1,4600)",(gw.client,AT))
        assert not reserve(db,gw.client,"order",AT+timedelta(minutes=2))
        assert reserve(db,gw.client,"order",AT+timedelta(days=1))


def test_freeze_split_and_priority(tmp_path):
    gw,broker,inst=setup_gateway(tmp_path)
    first=gw.plan(inst,"large","enter","DEMO",[Leg(P80,15,D("2"))])
    assert gw.drain(first.id)=="DONE"
    assert [o["units"] for o in broker.order_book()]==[10,5]
    entry=gw.plan(inst,"another","enter","DEMO",ENTRY)
    close=gw.plan(inst,"close","exit","DEMO",[Leg(P80,-15,D("1"))],position=first.position)
    assert gw.drain(entry.id)=="WAIT_PRIORITY"
    assert gw.drain(close.id)=="DONE"
    with gw._session() as db:
        assert db.execute("SELECT sum(realized-fee) AS total FROM executions").fetchone()["total"]==D("-15")
    with psycopg.connect(gw.dsn) as db:
        db.execute("UPDATE desk_v2.account_limits SET daily_loss=15 WHERE client_id=%s",(gw.client,))
    assert gw.drain(entry.id)=="NEEDS_RECON"


@pytest.mark.parametrize("field,value",[("capital",4999),("max_open",1)])
def test_capital_and_count_enforced_across_positions(tmp_path,field,value):
    from psycopg import sql
    gw,broker,inst=setup_gateway(tmp_path)
    gw.plan(inst,"already","enter","DEMO",ENTRY)
    with psycopg.connect(gw.dsn) as db:
        db.execute(sql.SQL("UPDATE desk_v2.account_limits SET {}=%s WHERE client_id=%s").format(sql.Identifier(field)),(value,gw.client))
    with pytest.raises(ValueError,match="exposure limit"):
        gw.plan(inst,"next","enter","DEMO",ENTRY)
    assert broker.order_book()==[]


def test_unsupported_order_type_fails_before_queue(tmp_path,monkeypatch):
    gw,broker,inst=setup_gateway(tmp_path)
    monkeypatch.setenv("DESK_ORDER_TYPE","MARKET")
    with pytest.raises(ValueError,match="LIMIT"):
        gw.plan(inst,"unsupported","enter","DEMO",ENTRY)
    assert broker.order_book()==[]


def test_cash_momentum_cannot_start_trades(tmp_path):
    gw,broker,inst=setup_gateway(tmp_path)
    with psycopg.connect(gw.dsn) as db:
        db.execute("UPDATE desk_v2.instances SET strategy='cash_momentum' WHERE id=%s",(inst,))
    with pytest.raises(ValueError,match="Cash Momentum"):
        gw.plan(inst,"disabled","enter","DEMO",ENTRY)
    assert broker.order_book()==[]
