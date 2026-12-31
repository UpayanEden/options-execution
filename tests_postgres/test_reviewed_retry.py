from datetime import datetime, time, timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from uuid import uuid4
from zoneinfo import ZoneInfo

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb
import pytest

from engine_v2.core.broker.paper import MarketSnapshot
from engine_v2.core.orders.gateway import AccountGateway
from engine_v2.core.orders.live_checks import ready
from engine_v2.core.orders.market_guard import EntryLimitOutsideQuote
from engine_v2.core.orders.plan import Instrument, Leg
from engine_v2.core.orders.retry import poll_reviewed_retry
from engine_v2.runners import Lease
from engine_v2.settings import server_settings
from test_trading import setup_gateway


@pytest.mark.parametrize("scenario", ["complete", "unexpected_order", "other_block", "cutoff", "lost_member", "restart", "cutoff_after_release", "extended", "extension_cutoff", "fixed"])
def test_only_reviewed_unsent_legs_can_resume(tmp_path, scenario):
    gw, broker, instance = setup_gateway(tmp_path)
    role = "demo_retry_" + uuid4().hex
    dsn = gw.dsn + " user=" + role
    lease = Lease(dsn, gw.client, instance, seconds=60)
    ist = ZoneInfo("Asia/Kolkata")
    now = datetime.now(ist).replace(hour=11, minute=0, second=0, microsecond=0)
    expiry = (now.date()+timedelta(days=60)).isoformat()
    contracts, quotes, market = [], [], {}
    for kind, strike, units, bid, ask in [("PE",90,10,"1","1.05"),("CE",110,10,"1.95","2"),
                                          ("PE",95,-10,"3","3.05"),("CE",105,-10,"3","3.05")]:
        c = Instrument(f"DEMO{strike}{kind}", "DEMO", kind, expiry, D(strike), 5, 20, D(".05"))
        contracts.append(Leg(c, units, D(ask if units>0 else bid)))
        quotes.append(dict(c.data(), at=now.isoformat(), bid=bid, ask=ask, last=bid, bid_size=10, ask_size=10))
        market[c.key] = D(bid), D(ask), 10, 10
    broker.market = MarketSnapshot(now, market, D(100000), D(1000))
    raw = dict(contracts=quotes, spot="100", spot_at=now.isoformat(), strike_universe={expiry:{"PE":[85,90,95,100],"CE":[100,105,110,115]}})
    snapshot = dict(at=now.isoformat(), symbols={"DEMO":raw}, trading_day=True,
                    reference=dict(day=str(now.date()),open=now.replace(hour=9).isoformat(),close=now.replace(hour=15).isoformat(),
                                   ban=[],ban_sha256="a"*64,freeze_sha256="b"*64,master="c"*20))
    with psycopg.connect(gw.dsn) as db:
        db.execute(sql.SQL("CREATE ROLE {} LOGIN").format(sql.Identifier(role)))
        db.execute(sql.SQL("GRANT desk_bound_worker TO {}").format(sql.Identifier(role)))
        db.execute("INSERT INTO desk_v2.execution_principals VALUES (%s,%s)",(role,gw.client))
        db.execute("INSERT INTO desk_v2.memberships VALUES (%s,'demo/full','full',now())",(gw.client,))
        db.execute("""UPDATE desk_v2.accounts SET generation=2,app_ref='demo',token=%s,
            renewed_at=now(),valid_until=extract(epoch FROM now())+3600, mode='live' WHERE client_id=%s""",(b'demo',gw.client))
        db.execute("""INSERT INTO desk_v2.mode_settings(client_id,ip_checked,v1_fenced,matched,min_paper_days)
            VALUES(%s,now(),now(),now(),0)""",(gw.client,))
        db.execute("""UPDATE desk_v2.instances SET settings=%s,symbols=ARRAY['DEMO'],entry_lots='{"DEMO":2}',
                   approved_live=true,enabled=true WHERE id=%s""",(Jsonb(dict(pinned=expiry,wing_points="5")),instance))
    assert lease.acquire()
    with psycopg.connect(gw.dsn) as db:
        db.execute("UPDATE desk_v2.runner_state SET reconciled=true WHERE instance_id=%s",(instance,))

    class SimulatedGateway(AccountGateway):
        execution_mode = "live"
        interrupt = True
        def _mode(self, mode):
            assert mode == "live" and not server_settings().live_trading_enabled
        def _current(self, db):
            assert db.execute("SELECT execution_session_current(%s,2,'demo') AS ok",(self.client,)).fetchone()["ok"]
        def _reserve_read(self, db):
            self._current(db)
        def _market(self, db, steps, operation, *, position=None, reviewed_entry=False):
            return broker.market
        def _retry_snapshot(self):
            return snapshot
        def _compare_positions(self, db):
            mismatches = super()._compare_positions(db)
            db.execute("SELECT worker_record_match(2,'demo',%s)",(not mismatches,))
            return mismatches
        def _send(self, db, step):
            if self.interrupt and step["seq"] == 1:
                self.interrupt = False
                raise EntryLimitOutsideQuote(D(1),D(2),D(3))
            return super()._send(db,step)

    def fake_orders():
        rows = [dict(order_id=o["id"],tag=o["tag"],tradingsymbol=o["contract"],status="COMPLETE") for o in broker.order_book()]
        if scenario == "unexpected_order":
            rows.append(dict(order_id="DEMO-OTHER",tag="DEMO-UNKNOWN",tradingsymbol="DEMO110CE",status="OPEN"))
        return rows
    online = SimulatedGateway(dsn,gw.client,broker,clock=lambda:now,lease=lease)
    online.kite = SimpleNamespace(api=SimpleNamespace(orders=fake_orders),generation=2)
    group = online.plan(instance,"review","enter","DEMO",contracts)
    assert online.drain(group.id) == "NEEDS_RECON"
    keys = [leg.contract.key for leg in contracts]
    with psycopg.connect(gw.dsn) as db:
        db.execute("SET LOCAL search_path=desk_v2,pg_catalog")
        db.execute("UPDATE order_steps SET state='NOT_SENT' WHERE group_id=%s AND seq>0",(group.id,))
        db.execute("UPDATE trade_positions SET reviewed_rev=rev WHERE id=%s",(group.position,))
        db.execute("INSERT INTO gateway_events(client_id,position_id,at_time,kind,detail) VALUES(%s,%s,clock_timestamp(),'PARTIAL_ENTRY_REVIEW','demonstration')",(gw.client,group.position))
        db.execute("SET LOCAL ROLE desk_runtime")
        db.execute("SELECT set_config('desk.subject','demo/full',true)")
        approve = "SELECT request_entry_retry(%s,%s,0,1,%s,10,29,false)"
        assert db.execute(approve, (gw.client,group.id,list(reversed(keys)))).fetchone()[0] == "blocked"
        decision = db.execute(approve, (gw.client,group.id,keys)).fetchone()[0]
        open_window = time(9,30) <= db.execute("SELECT (clock_timestamp() AT TIME ZONE 'Asia/Kolkata')::time").fetchone()[0] < time(14,40)
        assert decision == ("saved" if open_window else "blocked")
        if open_window:
            assert db.execute(approve, (gw.client,group.id,keys)).fetchone()[0] == "conflict"
        db.execute("RESET ROLE")
        # Replay the approved daytime record when CI runs after market hours.
        if not open_window:
            db.execute("""INSERT INTO entry_retries(group_id,client_id,position_id,position_rev,instance_rev,mode_rev,generation,
                requested_by,session_day,contracts,units,credit_floor) SELECT %s,%s,%s,0,i.revision,c.rev,2,'demo/full',%s,%s,10,29
                FROM instances i JOIN mode_settings c USING(client_id) WHERE i.id=%s""",
                       (group.id,gw.client,group.position,now.date(),keys,instance))
        if scenario == "other_block":
            db.execute("INSERT INTO recon_blocks VALUES(%s,'OTHER','live',now(),'separate incident')",(gw.client,))
        if scenario == "lost_member":
            db.execute("UPDATE memberships SET role='read' WHERE client_id=%s",(gw.client,))
        if scenario in ("extended", "extension_cutoff", "fixed"):
            db.execute("UPDATE entry_retries SET state='EXPIRED' WHERE group_id=%s", (group.id,))
            db.execute("SET LOCAL ROLE desk_runtime")
            extend = "SELECT extend_reviewed_entry(%s,%s,0,1)"
            db.execute("SELECT set_config('desk.subject','demo/other',true)")
            assert db.execute(extend, (gw.client,group.id)).fetchone()[0] == "blocked"
            db.execute("SELECT set_config('desk.subject','demo/full',true)")
            permitted = time(9,30) <= datetime.now(ist).time() < time(15,15)
            result = db.execute(extend,(gw.client,group.id)).fetchone()[0]
            assert result == ("saved" if permitted else "blocked")
            if permitted:
                assert db.execute(extend,(gw.client,group.id)).fetchone()[0] == "conflict"
            db.execute("RESET ROLE")
            if not permitted:
                db.execute("""UPDATE entry_retries SET cutoff=time '15:15',extended_by='demo/full',
                            extended_at=now(),state='WAITING' WHERE group_id=%s""",(group.id,))
            assert db.execute("""SELECT contracts,units,credit_floor FROM entry_retries WHERE group_id=%s""",
                              (group.id,)).fetchone() == (keys,10,D(29))
        if scenario == "fixed":
            db.execute("SET LOCAL ROLE desk_runtime")
            fn = "SELECT approve_fixed_retry(%s,%s,0,1,%s,10,%s,time '15:15')"
            db.execute("SELECT set_config('desk.subject','demo/other',true)")
            assert db.execute(fn,(gw.client,group.id,keys,29)).fetchone()[0] == "blocked"
            db.execute("SELECT set_config('desk.subject','demo/full',true)")
            assert db.execute(fn,(gw.client,group.id,keys,28)).fetchone()[0] == "conflict"
            assert db.execute(fn,(gw.client,group.id,keys[::-1],29)).fetchone()[0] == "conflict"
            result = db.execute(fn,(gw.client,group.id,keys,29)).fetchone()[0]
            assert result == ("saved" if permitted else "blocked")
            if permitted:
                assert db.execute(fn,(gw.client,group.id,keys,29)).fetchone()[0] == "conflict"
            db.execute("RESET ROLE")
            if not permitted:
                db.execute("UPDATE entry_retries SET fixed_strikes_by='demo/full',fixed_strikes_at=now() WHERE group_id=%s",(group.id,))
    if scenario in ("extended","extension_cutoff"):
        from dataclasses import replace
        now = now.replace(hour=15,minute=14 if scenario=="extended" else 15)
        snapshot["at"] = raw["spot_at"] = now.isoformat()
        snapshot["reference"]["close"] = now.replace(hour=15, minute=30).isoformat()
        for q in raw["contracts"]:
            q["at"] = now.isoformat()
        broker.market = replace(broker.market, at=now)
    if scenario == "cutoff":
        now = now.replace(hour=14,minute=40)
    raw["spot"] = "110"
    poll_reviewed_retry(online,snapshot)
    assert len(broker.order_book()) == 1
    raw["spot"] = "110" if scenario == "fixed" else "100"
    poll_reviewed_retry(online,snapshot)
    poll_reviewed_retry(online,snapshot)
    with online._session() as db:
        r = db.execute("SELECT state,prior_block,detail FROM entry_retries WHERE group_id=%s",(group.id,)).fetchone()
        if scenario in ("complete", "restart", "cutoff_after_release", "extended", "fixed"):
            assert r["state"] == "RELEASED" and r["prior_block"]["symbol"] == "DEMO", r["detail"]
            assert not ready(db,gw.client,instance,True)
            assert ready(db,gw.client,instance,True,group.id)
        else:
            assert r["state"] == ("EXPIRED" if scenario in ("cutoff","extension_cutoff") else "HELD")
            assert r["prior_block"] is None
    if scenario in ("complete", "restart", "cutoff_after_release", "extended", "fixed"):
        if scenario == "cutoff_after_release":
            now = now.replace(hour=14,minute=40)
            assert online.drain(group.id) == "NEEDS_RECON"
            assert len(broker.order_book()) == 1
            return
        if scenario == "restart":
            class Crash(Exception):
                pass
            def crash(boundary, seq):
                if (boundary,seq) == ("accepted",1):
                    raise Crash
            with pytest.raises(Crash):
                online.drain(group.id,checkpoint=crash)
            assert len(broker.order_book()) == 2
            assert online.drain(group.id,recover_only=True) == "WAIT_RECOVERY"
        assert online.drain(group.id) == "DONE"
        assert online.drain(group.id) == "DONE"
        assert [o["contract"] for o in broker.order_book()] == keys
        assert online.position(group.position)["state"] == "OPEN"
    else:
        assert online.drain(group.id) == "NEEDS_RECON"
        assert len(broker.order_book()) == 1
