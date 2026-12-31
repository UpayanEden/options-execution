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
    other = uuid4()
    with psycopg.connect(gw.dsn) as db:
        db.execute("INSERT INTO desk_v2.instances(id,client_id,strategy) VALUES (%s,%s,'iron_condor')",(other,gw.client))
    second=gw.plan(other,"order2","enter","DEMO",ENTRY)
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
    other = uuid4()
    with psycopg.connect(gw.dsn) as db:
        db.execute("INSERT INTO desk_v2.instances(id,client_id,strategy) VALUES (%s,%s,'iron_condor')",(other,gw.client))
    entry=gw.plan(other,"another","enter","DEMO",ENTRY)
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


def test_paper_review_cannot_authorize_live_exit(tmp_path):
    gateway, _, instance = setup_gateway(tmp_path)
    position = uuid4()
    with psycopg.connect(gateway.dsn) as db:
        db.execute("""INSERT INTO desk_v2.trade_positions
            (id,client_id,instance_id,symbol,mode,state,margin,opened) VALUES
            (%s,%s,%s,'DEMO','live','NEEDS_RECON',0,now())""", (position, gateway.client, instance))
    with pytest.raises(TradingDisabled):
        gateway.review_exit(position, "Operator requested review")
    assert gateway.position(position)["reviewed_rev"] is None


def test_paper_restart_cannot_certify_an_open_live_position(tmp_path):
    from engine_v2.runners import Lease
    gateway, _, instance = setup_gateway(tmp_path)
    lease = Lease(gateway.dsn, gateway.client, instance)
    assert lease.acquire()
    gateway.lease = lease
    with psycopg.connect(gateway.dsn) as db:
        db.execute("""INSERT INTO desk_v2.trade_positions
            (id,client_id,instance_id,symbol,mode,state,margin,opened) VALUES
            (%s,%s,%s,'DEMO','live','OPEN',100,now())""", (uuid4(), gateway.client, instance))
    assert lease.recovered(gateway) is False


def test_gateway_matches_kite_evidence_to_its_persisted_leg(tmp_path):
    from engine_v2.core.broker.kite import KiteExecutionSession
    gw, paper, instance = setup_gateway(tmp_path)
    group = gw.plan(instance, "entry", "enter", "DEMO", ENTRY)
    with psycopg.connect(gw.dsn) as db:
        db.execute("UPDATE desk_v2.accounts SET generation=2,valid_until=extract(epoch FROM now())::bigint+3600,token=%s WHERE client_id=%s",
                   (b"synthetic", gw.client))
        tag = db.execute("SELECT tag FROM desk_v2.order_steps WHERE group_id=%s and seq=0",
                         (group.id,)).fetchone()[0]

    class OfflineKite:
        def profile(self):
            return {"user_id": gw.client}

        def orders(self):
            return [dict(variety="regular", exchange="NFO", tradingsymbol="P80", instrument_token=123,
                         product="NRML", order_type="LIMIT", transaction_type="BUY", quantity=5,
                         price=2, tag=tag, validity="DAY", status="REJECTED", order_id="sim",
                         pending_quantity=0, filled_quantity=0)]

        def order_trades(self, oid):
            return []

    session = KiteExecutionSession(OfflineKite(), gw.client, 2, lambda *_: {})
    master = dict(segment="NFO-OPT", exchange="NFO", tradingsymbol="P80", name="DEMO", instrument_type="PE",
                  expiry="2026-01-27", strike=80, lot_size=5, tick_size="0.05", instrument_token=123)
    before = gw.position(group.position)
    result = gw.inspect_kite_step(group.id, 0, session, master, "DAY")
    assert result["status"] == "rejected" and not result["fills"]
    assert gw.position(group.position) == before and paper.order_book() == []
    with psycopg.connect(gw.dsn) as db:
        db.execute("UPDATE desk_v2.accounts SET generation=3 WHERE client_id=%s", (gw.client,))
    with pytest.raises(TradingDisabled):
        gw.inspect_kite_step(group.id, 0, session, master, "DAY")


def test_prepared_kite_gateway_remains_fenced_without_owner_enablement(tmp_path):
    from engine_v2.core.broker.kite import KiteExecutionSession
    from engine_v2.core.orders.gateway import KiteAccountGateway
    from engine_v2.runners import Lease
    gw, paper, instance = setup_gateway(tmp_path)

    class FakeKite:
        def profile(self):
            return {"user_id": gw.client}

        def place_order(self, **kwargs):
            pytest.fail("An order escaped the live fence")

    session = KiteExecutionSession(FakeKite(), gw.client, 1, lambda *_: {})
    lease = Lease(gw.dsn, gw.client, instance)
    assert lease.acquire()
    online = KiteAccountGateway(gw.dsn, gw.client, session, lease=lease,
                                master={}, validity_for=lambda *args: "DAY",
                                risk_for=lambda *args: market())
    with pytest.raises(TradingDisabled):
        online.plan(instance, "blocked", "enter", "DEMO", ENTRY, mode="live")
    assert paper.order_book() == []


def test_kite_session_attestation_is_principal_and_generation_bound(tmp_path):
    gateway, _, _ = setup_gateway(tmp_path)
    with psycopg.connect(gateway.dsn) as db:
        db.execute("""UPDATE desk_v2.accounts SET app_ref='simulation',generation=3,token=%s,
            renewed_at=now(),valid_until=extract(epoch FROM now())::bigint+3600 WHERE client_id=%s""",
            (b"simulation",gateway.client))
        args = (gateway.client,3,"simulation")
        proof = "SELECT desk_v2.execution_session_current(%s,%s,%s)"
        assert not db.execute(proof,args).fetchone()[0]
        db.execute("INSERT INTO desk_v2.execution_principals VALUES(session_user,%s)",(gateway.client,))
        assert db.execute(proof,args).fetchone()[0]
        assert not db.execute(proof,(gateway.client,3,"wrong")).fetchone()[0]
        assert not db.execute("SELECT desk_v2.reject_execution_session(%s,2)",(gateway.client,)).fetchone()[0]
        assert db.execute("SELECT desk_v2.reject_execution_session(%s,3)",(gateway.client,)).fetchone()[0]
        assert not db.execute(proof,args).fetchone()[0]
        db.rollback()


@pytest.mark.parametrize("failure", ["timeout", "conflicting_ack"])
@pytest.mark.parametrize("fees_pending", [False, True])
def test_offline_kite_shift_recovers_only_confirmed_order_identity(tmp_path, failure, fees_pending):
    """Exercise the wire path in a network-blocked process; fake admission is local to this test."""
    from datetime import timedelta
    from hashlib import sha256
    from engine_v2.core.broker.kite import KiteExecutionSession
    from engine_v2.core.orders.gateway import KiteAccountGateway
    from engine_v2.runners import Lease
    from engine_v2.settings import server_settings
    gw, _, instance = setup_gateway(tmp_path)
    # A dedicated synthetic DB login ensures broker credentials cannot cross account scope.
    role = "fake_" + uuid4().hex
    dsn = gw.dsn + " user=" + role
    lease = Lease(dsn, gw.client, instance, seconds=60)
    contracts = {leg.contract.key:leg.contract for leg in ENTRY + SHIFT}
    now = datetime.now(timezone.utc)
    from dataclasses import replace
    contracts = {key:replace(c,expiry=(now.date()+timedelta(days=20)).isoformat()) for key,c in contracts.items()}
    master = {key:dict(name=c.underlying,instrument_type=c.kind,segment="NFO-OPT",exchange="NFO",
                       tradingsymbol=key,expiry=c.expiry,strike=c.strike,lot_size=c.lot,tick_size=c.tick,
                       instrument_token=i) for i,(key,c) in enumerate(contracts.items(),1)}

    class SimulatedKite:
        api_key = "simulation"
        def __init__(self):
            self.book = []
            self.net = {}
            self.interrupt = False

        def profile(self):
            return {"user_id":gw.client}

        def place_order(self, **params):
            oid = str(len(self.book)+1)
            key = params["tradingsymbol"]
            qty = params["quantity"]
            self.book.append(dict(params, order_id=oid, filled_quantity=qty, pending_quantity=0,
                                  status="COMPLETE", instrument_token=master[key]["instrument_token"]))
            self.net[key] = self.net.get(key,0) + (qty if params["transaction_type"]=="BUY" else -qty)
            if self.interrupt:
                self.interrupt = False
                if failure == "timeout":
                    raise TimeoutError()
                return "different-acknowledgement"
            return oid

        def orders(self):
            return list(self.book)

        def order_trades(self, oid):
            row = self.book[int(oid)-1]
            return [dict(row,trade_id="fill"+oid,average_price=row["price"],fill_timestamp=now)]

        def positions(self):
            return {"net":[dict(exchange="NFO",product="NRML",tradingsymbol=k,quantity=v)
                           for k,v in self.net.items()]}

    api = SimulatedKite()
    class OfflineGateway(KiteAccountGateway):
        def _mode(self, mode):
            assert type(self.kite.api) is SimulatedKite
            assert mode == "live" and not server_settings().live_trading_enabled

    with psycopg.connect(gw.dsn) as db:
        from psycopg import sql
        db.execute(sql.SQL("CREATE USER {}").format(sql.Identifier(role)))
        db.execute(sql.SQL("GRANT desk_gateway TO {}").format(sql.Identifier(role)))
        db.execute("INSERT INTO desk_v2.execution_principals VALUES (%s,%s)",(role,gw.client))
        db.execute("""UPDATE desk_v2.accounts SET generation=2,app_ref=%s,token=%s,renewed_at=now(),
             valid_until=extract(epoch FROM now())::bigint+3600,mode='live' WHERE client_id=%s""",
             (sha256(api.api_key.encode()).hexdigest(),b"simulation",gw.client))
        db.execute("""INSERT INTO desk_v2.mode_settings(client_id,ip_checked,v1_fenced,matched,min_paper_days)
            VALUES(%s,now(),now(),now(),0)""",(gw.client,))
        db.execute("UPDATE desk_v2.instances SET approved_live=true,enabled=true WHERE id=%s",(instance,))
        db.execute("""UPDATE desk_v2.instances SET symbols=ARRAY['DEMO'],entry_lots=jsonb_build_object('DEMO',1),
                      settings=jsonb_build_object('pinned',%s::text) WHERE id=%s""", (contracts["P80"].expiry,instance))
    assert lease.acquire()
    with psycopg.connect(gw.dsn) as db:
        db.execute("UPDATE desk_v2.runner_state SET allow_entries=true,reconciled=true WHERE instance_id=%s",(instance,))
        if fees_pending:
            db.execute("UPDATE desk_v2.account_limits SET daily_loss=NULL,daily_loss_disabled=true WHERE client_id=%s",(gw.client,))
    session = KiteExecutionSession(api,gw.client,2,lambda oid,ts:{t["trade_id"]:None if fees_pending else D("0.10") for t in ts})
    def risk(steps, operation):
        assert steps and operation in ("enter","adjust")
        return replace(market(),at=datetime.now(timezone.utc))
    online = OfflineGateway(dsn,gw.client,session,lease=lease,master=master,
                            validity_for=lambda operation,step:"DAY",risk_for=risk)
    def legs(items):
        return [Leg(contracts[x.contract.key],x.units,x.limit) for x in items]
    initial = online.plan(instance,"entry","enter","DEMO",legs(ENTRY))
    assert online.drain(initial.id)=="DONE"
    with psycopg.connect(gw.dsn) as db:
        pending = db.execute("SELECT count(*) FROM desk_v2.executions WHERE client_id=%s AND fee IS NULL",
                             (gw.client,)).fetchone()[0]
        assert pending == (4 if fees_pending else 0)
        db.execute("""INSERT INTO desk_v2.confirmed_execution_charges(client_id,mode,broker_id,trade_id,amount,evidence_sha256)
                   SELECT client_id,mode,broker_id,trade_id,0.10,repeat('a',64)
                   FROM desk_v2.executions WHERE client_id=%s AND fee IS NULL""",(gw.client,))
    shift = online.plan(instance,"shift","adjust","DEMO",legs(SHIFT),position=initial.position)
    api.interrupt = True
    result = online.drain(shift.id)
    if result == "WAIT_BUDGET":
        import time
        time.sleep(1.05)
        result = online.drain(shift.id)
    if failure == "conflicting_ack":
        assert result == "NEEDS_RECON" and online.drain(shift.id) == "NEEDS_RECON"
        assert len(api.book) == 5
    else:
        assert result == "DONE" and online.drain(shift.id) == "DONE"
        assert len(api.book) == len({o["tag"] for o in api.book}) == 8
        assert online.reconcile() == {}


def test_paper_only_lease_cannot_certify_an_approved_live_instance(tmp_path):
    from engine_v2.runners import Lease
    gateway, _, instance = setup_gateway(tmp_path)
    lease = Lease(gateway.dsn, gateway.client, instance)
    assert lease.acquire()
    gateway.lease = lease
    with psycopg.connect(gateway.dsn) as db:
        db.execute("UPDATE desk_v2.accounts SET mode='live' WHERE client_id=%s", (gateway.client,))
        db.execute("UPDATE desk_v2.instances SET approved_live=true WHERE id=%s", (instance,))
    assert not lease.recovered(gateway)


def test_waived_daily_loss_retains_margin_reservations_and_position_count(tmp_path):
    from dataclasses import replace
    from engine_v2.core.orders.store import account_session, check_risk
    gateway, broker, instance = setup_gateway(tmp_path)
    with psycopg.connect(gateway.dsn) as db:
        db.execute("""UPDATE desk_v2.account_limits SET daily_loss=NULL,daily_loss_disabled=true,
                      capital=NULL,broker_capital=true,max_open=2 WHERE client_id=%s""",(gateway.client,))
    enter(gateway, instance)
    with account_session(gateway.dsn, gateway.client) as db:
        def check(available, required):
            check_risk(db, gateway.client, "paper", "enter", None,
                       replace(broker.market, available=D(available), required=D(required)), AT)
        check("10000","5000")
        with pytest.raises(ValueError,match="exposure limit"):
            check("9999","5000")
        with pytest.raises(ValueError,match="margin"):
            check("100","5000")
    with psycopg.connect(gateway.dsn) as db:
        db.execute("UPDATE desk_v2.account_limits SET max_open=1 WHERE client_id=%s",(gateway.client,))
    with account_session(gateway.dsn, gateway.client) as db:
        with pytest.raises(ValueError,match="exposure limit"):
            check_risk(db,gateway.client,"paper","enter",None,broker.market,AT)


def test_second_entry_for_same_stock_and_instance_cannot_open_a_duplicate(tmp_path):
    gw, fake, instance = setup_gateway(tmp_path)
    first = gw.plan(instance,"signal-A","enter","DEMO",ENTRY)
    with pytest.raises(ValueError,match="already"):
        gw.plan(instance,"signal-B","enter","DEMO",ENTRY)
    assert gw.plan(instance,"signal-A","enter","DEMO",ENTRY).id == first.id
    assert not fake.order_book()


def test_quote_moves_before_second_hedge_is_sent(tmp_path, monkeypatch):
    from engine_v2.core.orders.market_guard import EntryLimitOutsideQuote
    gateway, broker, instance = setup_gateway(tmp_path)
    group = gateway.plan(instance, "moving-hedge", "enter", "DEMO", ENTRY)
    original = gateway._send
    calls = []
    def dispatch(db, step):
        calls.append(step["seq"])
        if step["seq"] == 1:
            raise EntryLimitOutsideQuote(D("10.05"), D("10.10"), D("10.20"))
        return original(db, step)
    monkeypatch.setattr(gateway, "_send", dispatch)
    assert gateway.drain(group.id) == "NEEDS_RECON"
    assert gateway.drain(group.id) == "NEEDS_RECON"
    assert calls == [0, 1] and len(broker.order_book()) == 1
    with gateway._session() as db:
        steps = db.execute("SELECT state FROM order_steps WHERE group_id=%s ORDER BY seq", (group.id,)).fetchall()
        reason = db.execute("SELECT detail FROM gateway_events WHERE position_id=%s AND kind='NEEDS_RECON'", (group.position,)).fetchone()
        assert [row["state"] for row in steps] == ["FILLED","NOT_SENT","READY","READY"]
        assert "10.05" in reason["detail"] and "10.10" in reason["detail"]
