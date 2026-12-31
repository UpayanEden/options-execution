from datetime import timedelta
import multiprocessing
import os
import time
from uuid import uuid4

import psycopg
import pytest

from test_trading import AT, D, ENTRY, SHIFT, setup_gateway, market
from engine_v2.core.orders.gateway import AccountGateway
from engine_v2.runners import Lease, LeaseLost, supervise, request_stop


def test_only_current_lease_can_decide_and_stop_manages_exposure(tmp_path):
    gw,broker,inst=setup_gateway(tmp_path)
    lease=Lease(gw.dsn,gw.client,inst)
    assert lease.acquire()
    assert not Lease(gw.dsn,gw.client,inst).acquire()
    with pytest.raises(LeaseLost):
        gw.plan(inst,"outside","enter","DEMO",ENTRY)
    owned=AccountGateway(gw.dsn,gw.client,broker,clock=lambda:AT,lease=lease)
    lease.recovered(owned)
    entry=owned.plan(inst,"entry","enter","DEMO",ENTRY)
    assert owned.drain(entry.id)=="DONE"
    assert request_stop(gw.dsn,gw.client,inst)=="MANAGING"
    with pytest.raises(ValueError,match="stopped"):
        owned.plan(inst,"again","enter","DEMO",ENTRY)
    shift=owned.plan(inst,"shift","adjust","DEMO",SHIFT,position=entry.position)
    assert owned.drain(shift.id)=="DONE"
    with psycopg.connect(gw.dsn) as db:
        db.execute("UPDATE desk_v2.runner_state SET expires=clock_timestamp()-interval '1 second' WHERE instance_id=%s",(inst,))
    successor=Lease(gw.dsn,gw.client,inst)
    assert successor.acquire() and successor.epoch>lease.epoch
    assert not lease.heartbeat()
    with pytest.raises(LeaseLost):
        owned.plan(inst,"late","adjust","DEMO",SHIFT,position=entry.position)


def _worker(identifier,directory):
    from pathlib import Path
    (Path(directory)/identifier).write_text(str(os.getpid()))
    while True:
        time.sleep(.05)


def test_supervisor_restarts_one_crashed_worker_and_preserves_sibling(tmp_path):
    import signal
    processes={}
    def factory(key):
        return multiprocessing.get_context("fork").Process(target=_worker,args=(key,tmp_path))
    try:
        supervise(processes,("a","b"),factory)
        a,b=processes["a"],processes["b"]
        os.kill(a.pid,signal.SIGKILL)
        a.join(3)
        supervise(processes,("a","b"),factory)
        assert processes["a"].pid!=a.pid
        assert processes["b"].pid==b.pid and b.is_alive()
    finally:
        for process in processes.values():
            process.terminate()
            process.join(3)


def test_stale_epoch_cannot_dispatch_already_planned_order(tmp_path):
    gw,broker,inst=setup_gateway(tmp_path)
    lease=Lease(gw.dsn,gw.client,inst)
    assert lease.acquire()
    managed=AccountGateway(gw.dsn,gw.client,broker,clock=lambda:AT,lease=lease)
    lease.recovered(managed)
    group=managed.plan(inst,"before-loss","enter","DEMO",ENTRY)
    lease.release()
    with pytest.raises(LeaseLost):
        managed.drain(group.id)
    assert not broker.order_book()


def test_normal_runner_tick_uses_saved_stock_list_and_fills(tmp_path):
    from engine_v2.run_instances import tick
    from psycopg.types.json import Jsonb
    gw,broker,inst=setup_gateway(tmp_path)
    lease=Lease(gw.dsn,gw.client,inst)
    assert lease.acquire()
    managed=AccountGateway(gw.dsn,gw.client,broker,clock=lambda:AT,lease=lease)
    assert lease.recovered(managed)
    with psycopg.connect(gw.dsn) as db:
        db.execute("UPDATE desk_v2.instances SET enabled=true,symbols=ARRAY['DEMO'],settings=%s WHERE id=%s",
                   (Jsonb({"wing_points":"5"}),inst))
    stamp=AT.isoformat()
    contracts=[]
    for kind in ("PE","CE"):
        for k in range(80,121,5):
            bid=D(6) if k in (95,105) else D(2)
            contracts.append(dict(key=f"{kind}{k}",kind=kind,expiry="2026-01-27",strike=str(k),lot=5,
                freeze=50,tick=".05",bid=str(bid),ask=str(bid+D(".05")),bid_size=50,ask_size=50,at=stamp))
    symbol=dict(contracts=contracts,spot="100",spot_at=stamp,units=5,required="5000",guards_verified=True)
    feed=dict(at=stamp,trading_day=True,available="100000",symbols={"DEMO":symbol})
    assert tick(managed,lease,feed,AT)=="RUNNING"
    assert len(broker.order_book())==4
    assert tick(managed,lease,feed,AT)=="RUNNING" and len(broker.order_book())==4
    assert tick(managed,lease,feed,AT+timedelta(seconds=11))=="STALE"
    assert request_stop(gw.dsn,gw.client,inst)=="MANAGING"
    symbol["spot"]="95"
    assert tick(managed,lease,feed,AT)=="MANAGING"
    assert len(broker.order_book())==8

    # The filled shift reduced gross cash from 39.50 to 19.00. The new put short
    # is 90. The retired 95 strike must no longer qualify the quarter-credit exit.
    broker.fee=lambda *_: D(2)
    from engine_v2.run_instances import current_position
    with managed._session() as db:
        pos=db.execute("SELECT * FROM trade_positions WHERE instance_id=%s",(inst,)).fetchone()
        marked=current_position(db,pos)
        assert marked.opening_cash==D("39.5") and marked.running_cash==D(19)
        assert marked.short_put=="PE90"
    for row in contracts:
        if row["key"]=="CE105":
            row.update(bid="2.75", ask="2.80", ask_size=2, asks=[{"price":"2.80","size":2},{"price":"3.05","size":3}])
        if row["key"]=="PE90":
            row.update(bid="2.80",ask="2.85")
    assert tick(managed,lease,feed,AT)=="MANAGING"
    assert len(broker.order_book())==8
    symbol["spot"]="90"
    exit_at=AT+timedelta(seconds=2)
    feed["at"]=symbol["spot_at"]=exit_at.isoformat()
    for row in contracts:
        row["at"]=exit_at.isoformat()
    managed.clock=lambda:exit_at
    assert tick(managed,lease,feed,exit_at)=="MANAGING"
    assert managed.position(pos["id"])["state"]=="CLOSED"
    assert len(broker.order_book())==12
    with managed._session() as db:
        result=db.execute("SELECT sum(realized) AS gross,sum(fee) AS fees FROM executions WHERE position_id=%s",
                          (pos["id"],)).fetchone()
        assert result=={"gross":D(10),"fees":D(8)}
        reason=db.execute("SELECT payload->>'reason' AS reason FROM order_groups WHERE operation='exit'").fetchone()
        assert "25%" in reason["reason"]


def test_recovery_only_confirms_accepted_leg_before_continuing_existing_group(tmp_path):
    from engine_v2.runners import Lease
    from test_trading import setup_gateway, ENTRY
    gw,broker,instance=setup_gateway(tmp_path)
    lease=Lease(gw.dsn,gw.client,instance)
    assert lease.acquire()
    gw.lease=lease
    assert lease.recovered(gw)
    group=gw.plan(instance,"demo-recover","enter","DEMO",ENTRY)
    def crash(stage,seq):
        if stage=="accepted" and seq==0:
            raise RuntimeError("synthetic crash")
    import pytest
    with pytest.raises(RuntimeError,match="synthetic crash"):
        gw.drain(group.id,checkpoint=crash)
    lease.release()
    replacement=Lease(gw.dsn,gw.client,instance)
    assert replacement.acquire()
    gw.lease=replacement
    assert gw.drain(group.id,recover_only=True)=="WAIT_RECOVERY"
    assert len(broker.order_book())==1
    assert replacement.recovered(gw)
    assert gw.drain(group.id)=="DONE"
    assert len({row["tag"] for row in broker.order_book()})==len(broker.order_book())==4
