"""Account-scoped order planning, dispatch and recovery."""
from decimal import Decimal

from engine_v2.core.broker.fake import FakeBroker
from engine_v2.settings import server_settings


class TradingDisabled(PermissionError):
    pass


class ReadBudgetExhausted(Exception):
    """Wait for read budget with the saved order still in SENDING state."""


class OrderGateway:
    def __init__(self, broker: FakeBroker):
        if type(broker) is not FakeBroker:
            raise TypeError("Phase 1 accepts only the in-memory fake broker")
        self._paper = broker

    def _broker_for(self, mode: str) -> FakeBroker:
        if mode == "live":
            if not server_settings().live_trading_enabled:
                raise TradingDisabled("Live trading is disabled on the server")
            raise TradingDisabled("No live adapter is installed")
        if mode != "paper":
            raise ValueError("Unknown execution mode")
        return self._paper

    def submit(self, mode: str, contract: str, units: int, price: Decimal) -> str:
        return self._broker_for(mode).place_order(contract, units, price)

    def amend(self, mode: str, order_id: str, price: Decimal):
        self._broker_for(mode).modify_order(order_id, price)

    def cancel(self, mode: str, order_id: str):
        self._broker_for(mode).cancel_order(order_id)


class AccountGateway:
    """Durable gateway for a single account and execution mode."""

    execution_mode = "paper"

    def _prepare(self, db, steps, operation):
        return steps

    def _market(self, db, steps, operation, *, position=None):
        return self.broker.market

    def _send(self, db, step):
        return self.broker.place_order(step["tag"], step["spec"], self.clock())

    def _matches(self, db, step):
        return [o for o in self.broker.order_book() if o["tag"] == step["tag"]]

    def _positions(self, db, expected):
        return self.broker.positions()

    def __init__(self,dsn,client,broker,*,clock=None,lease=None):
        from datetime import datetime,timezone
        from ..broker.paper import PaperBroker
        if type(broker) is not PaperBroker:
            raise TypeError("Expected an isolated paper broker")
        self.lease=lease
        broker.bind_account(client)
        self.dsn,self.client,self.broker=dsn,client,broker
        self.clock=clock or (lambda:datetime.now(timezone.utc))

    @staticmethod
    def _mode(mode):
        if mode=="live":
            if not server_settings().live_trading_enabled:
                raise TradingDisabled("Live trading is disabled on the server")
            raise TradingDisabled("Live broker transport is unavailable")
        if server_settings().order_type != "LIMIT":
            raise ValueError("Paper gateway requires LIMIT orders")
        if mode!="paper":
            raise ValueError("Unknown trading mode")

    def _session(self):
        from .store import account_session
        return account_session(self.dsn,self.client)

    def position(self,position):
        from .store import one
        with self._session() as db:
            return one(db,"SELECT * FROM trade_positions WHERE id=%s",(position,))

    def inventory(self,position):
        from .store import inventory
        with self._session() as db:
            return {key:qty for key,(_,qty) in inventory(db,position).items()}

    def plan(self,instance,key,operation,symbol,legs,*,position=None,mode=None,reason=""):
        from hashlib import sha256
        from uuid import uuid4
        from psycopg.types.json import Jsonb
        from .plan import ordered_steps,check_protection,Group
        from .store import check_risk,inventory,one
        priorities={"exit":0,"adjust":1,"enter":2}
        if operation not in priorities or not key or len(key)>150 or not symbol:
            raise ValueError("Invalid decision identity")
        steps=ordered_steps(legs,symbol)
        at=self.clock()
        with self._session() as db, db.transaction():
            account=one(db,"SELECT mode FROM accounts WHERE client_id=%s",(self.client,))
            owned=one(db,"SELECT mode FROM trade_positions WHERE id=%s",(position,)) if position else None
            deployment=one(db,"SELECT approved_live,strategy,settings,symbols,entry_lots FROM instances WHERE id=%s",(instance,))
            if not deployment:
                raise ValueError("Unknown strategy instance for account")
            destination=owned["mode"] if owned else ("live" if account["mode"]=="live" and deployment["approved_live"] else "paper")
            if destination=="live":
                from .live_checks import ready
                if not ready(db,self.client,instance,operation=="enter"):
                    raise TradingDisabled("Live account or instance prerequisites are incomplete")
            if mode=="live":
                self._mode(mode)
            if mode is not None and mode!=destination:
                raise TradingDisabled("Mode differs from the account or existing position")
            mode=destination
            self._mode(mode)
            if mode == "live" and operation == "enter":
                from ..broker.kite import verify_entry_sizing
                verify_entry_sizing(deployment, symbol, legs)
            steps=self._prepare(db,steps,operation)
            payload=dict(operation=operation,mode=mode,symbol=symbol,position=str(position) if position else None,
                         steps=steps,reason=reason)
            from engine_v2.runners import fence
            fence(db,instance,self.lease,operation)
            old=one(db,"SELECT * FROM order_groups WHERE instance_id=%s AND request_key=%s",(instance,key))
            if old:
                if old["payload"]!=payload:
                    raise ValueError("Idempotency key already identifies a different decision")
                return Group(old["id"],old["position_id"])
            if operation!="exit" and deployment["strategy"] in {"cash_momentum","momentum"}:
                raise ValueError("Cash Momentum is disabled")
            if operation!="exit" and one(db,"SELECT 1 FROM recon_blocks WHERE mode=%s AND symbol IN (%s,'*')",(mode,symbol)):
                raise ValueError("Reconciliation is required")
            market=self._market(db,steps,operation,position=position)
            check_risk(db,self.client,mode,operation,position,market,self.clock())
            if operation=="enter" and one(db, """SELECT 1 FROM trade_positions WHERE instance_id=%s
                    AND symbol=%s AND mode=%s AND state<>'CLOSED' LIMIT 1""",(instance,symbol,mode)):
                raise ValueError("This strategy instance already has an outstanding position on the stock")
            if operation=="enter":
                if position is not None:
                    raise ValueError("Entry cannot reuse a position")
                position=uuid4()
                db.execute("""INSERT INTO trade_positions(id,client_id,instance_id,symbol,mode,state,margin,opened)
                    VALUES (%s,%s,%s,%s,%s,'ENTERING',%s,%s)""",
                    (position,self.client,instance,symbol,mode,market.required,at))
            else:
                pos=one(db,"SELECT * FROM trade_positions WHERE id=%s AND instance_id=%s AND mode=%s AND symbol=%s",
                        (position,instance,mode,symbol))
                if not pos or (pos["state"]!="OPEN" and not (pos["state"]=="SIDE_FLAT" and operation=="exit") and not (pos["state"]=="NEEDS_RECON" and
                           operation=="exit" and pos["reviewed_rev"]==pos["rev"])):
                    raise ValueError("Position is unavailable for this operation")
                db.execute("""UPDATE trade_positions SET state=%s,reviewed_rev=NULL,margin=greatest(margin,%s) WHERE id=%s""",
                           ("EXITING" if operation=="exit" else "SHIFTING",
                            market.required if operation=="adjust" else 0,position))
            book=inventory(db,position)
            for step in steps:
                c,units=step["contract"],step["units"]
                saved,held=book.get(c["key"],(c,0))
                if saved!=c:
                    raise ValueError("Instrument metadata changed")
                if operation=="exit" and (held*units>=0 or abs(units)>abs(held)):
                    raise ValueError("Exit would increase exposure")
                book[c["key"]]=(c,held+units)
                check_protection(book)
            if operation=="exit" and any(qty for _,qty in book.values()):
                raise ValueError("Full exit must cover all remaining legs")
            gid=uuid4()
            db.execute("INSERT INTO order_groups VALUES (%s,%s,%s,%s,%s,%s,%s,'ACTIVE',%s,%s)",
                       (gid,self.client,position,instance,key,Jsonb(payload),operation,at,priorities[operation]))
            for seq,step in enumerate(steps):
                tag=sha256(f"{instance}/{position}/{gid}/{seq}".encode()).hexdigest()[:20]
                db.execute("INSERT INTO order_steps(client_id,group_id,seq,tag,spec) VALUES (%s,%s,%s,%s,%s)",
                           (self.client,gid,seq,tag,Jsonb(step)))
            return Group(gid,position)

    def _block(self,db,pos,group,reason):
        from .store import alert
        with db.transaction():
            alert(db,pos,self.clock(),reason)
            db.execute("UPDATE order_groups SET state='NEEDS_RECON' WHERE id=%s",(group,))
        return "NEEDS_RECON"

    def drain(self,group,*,checkpoint=lambda boundary,seq:None,recover_only=False):
        """Recover an outstanding tag before considering any further submission."""
        from .store import one,reserve,post_fills,check_risk
        from .market_guard import EntryLimitOutsideQuote, RetryQuoteChanged
        while True:
            with self._session() as db:
                action=one(db,"SELECT * FROM order_groups WHERE id=%s",(group,))
                if not action:
                    raise ValueError("Unknown group")
                from engine_v2.runners import fence
                fence(db,action["instance_id"],self.lease)
                if action["state"]!="ACTIVE":
                    return action["state"]
                pos=one(db,"SELECT * FROM trade_positions WHERE id=%s",(action["position_id"],))
                if pos["mode"]!=self.execution_mode:
                    raise TradingDisabled("The position belongs to a different broker transport")
                step=one(db,"SELECT * FROM order_steps WHERE group_id=%s AND state<>'FILLED' ORDER BY seq LIMIT 1",(group,))
                if not step:
                    with db.transaction():
                        state="CLOSED" if action["operation"]=="exit" else "OPEN"
                        db.execute("UPDATE trade_positions SET state=%s,rev=rev+1 WHERE id=%s",(state,pos["id"]))
                        db.execute("UPDATE order_groups SET state='DONE' WHERE id=%s",(group,))
                    return "DONE"
                seq=step["seq"]
                if step["state"]=="READY":
                    if recover_only:
                        return "WAIT_RECOVERY"
                    if pos["mode"]=="live":
                        from .live_checks import ready
                        from .retry import refresh_released_limits
                        retry_status = refresh_released_limits(self, db, action, pos, step)
                        if retry_status:
                            return retry_status
                        if not ready(db,self.client,action["instance_id"],action["operation"]=="enter",group):
                            return self._block(db,pos,group,"Live dispatch prerequisites changed")
                    self._mode(pos["mode"])
                    if action["operation"]!="exit" and one(db,"SELECT 1 FROM recon_blocks WHERE mode=%s AND symbol IN (%s,'*')",(pos["mode"],pos["symbol"])):
                        return self._block(db,pos,group,"Symbol is held for reconciliation")
                    if one(db,"SELECT 1 FROM order_groups WHERE state='ACTIVE' AND priority<%s",(action["priority"],)):
                        return "WAIT_PRIORITY"
                    try:
                        risk_options = {"reviewed_entry": True} if action.get("reviewed_entry") else {}
                        market=self._market(db,action["payload"]["steps"][seq:],action["operation"],position=pos["id"],**risk_options)
                        check_risk(db,self.client,pos["mode"],action["operation"],pos["id"],market,self.clock())
                    except ValueError:
                        return self._block(db,pos,group,"Risk check failed before dispatch")
                    try:
                        fence(db,action["instance_id"],self.lease,action["operation"])
                    except ValueError:
                        return self._block(db,pos,group,"Entry stopped before further dispatch")
                    checkpoint("ready",seq)
                    with db.transaction():
                        if not reserve(db,self.client,"order",self.clock()):
                            return "WAIT_BUDGET"
                        db.execute("UPDATE order_steps SET state='SENDING' WHERE group_id=%s AND seq=%s",(group,seq))
                    checkpoint("sending",seq)
                    fence(db,action["instance_id"],self.lease)
                    try:
                        acknowledgement = self._send(db,step)
                        if isinstance(acknowledgement, str) and acknowledgement:
                            with db.transaction():
                                db.execute("UPDATE order_steps SET broker_id=%s WHERE group_id=%s AND seq=%s",
                                           (acknowledgement, group, seq))
                            step["broker_id"] = acknowledgement
                    except RetryQuoteChanged:
                        # Raised only by the local retry quote check before entering the SDK.
                        with db.transaction():
                            db.execute("""UPDATE order_steps SET state='READY' WHERE group_id=%s AND seq=%s
                                          AND state='SENDING' AND broker_id IS NULL""", (group,seq))
                        return "WAIT_RETRY_MARKET"
                    except EntryLimitOutsideQuote as exc:
                        # This exception is raised before the broker call. Transport
                        # errors keep SENDING and go through broker tag reconciliation.
                        with db.transaction():
                            db.execute("""UPDATE order_steps SET state='NOT_SENT'
                                       WHERE group_id=%s AND seq=%s AND state='SENDING' AND broker_id IS NULL""",
                                       (group,seq))
                            return self._block(db,pos,group,str(exc))
                    except (ValueError, KeyError, TypeError, ArithmeticError):
                        return self._block(db,pos,group,"Saved order cannot be dispatched safely")
                    except (OSError,TimeoutError):
                        pass  # Delivery is unknown. Reconcile the tag immediately.
                    checkpoint("accepted",seq)
                try:
                    matches=self._matches(db,step)
                except ReadBudgetExhausted:
                    return "WAIT_BUDGET"
                except (OSError,KeyError,TypeError,ValueError,ArithmeticError):
                    return self._block(db,pos,group,"Order book unavailable")
                if len(matches)!=1:
                    return self._block(db,pos,group,"Missing or ambiguous broker confirmation")
                order=matches[0]
                try:
                    with db.transaction():
                        filled=post_fills(db,pos,step,order)
                        complete=(order["status"]=="complete" and filled==abs(step["spec"]["units"]))
                        if complete:
                            db.execute("UPDATE order_steps SET state='FILLED',broker_id=%s WHERE group_id=%s AND seq=%s",
                                       (order["id"],group,seq))
                        else:
                            db.execute("UPDATE order_steps SET state='REVIEW',broker_id=%s WHERE group_id=%s AND seq=%s",
                                       (order["id"],group,seq))
                            return self._block(db,pos,group,"Partial, rejected, cancelled or unsettled order")
                except (ValueError,ArithmeticError,KeyError,TypeError):
                    return self._block(db,pos,group,"Broker execution evidence is inconsistent")
                checkpoint("applied",seq)

    def inspect_kite_step(self, group, seq, session, instrument, validity):
        """Compare broker evidence with a saved leg without sending or advancing an order."""
        from ..broker.kite import KiteExecutionSession, KiteOption
        from .store import one, reserve
        if not isinstance(session, KiteExecutionSession) or session.client != self.client:
            raise TradingDisabled("Broker session belongs to a different account")
        current = """SELECT generation FROM accounts WHERE client_id=%s AND token IS NOT NULL
                     AND valid_until>extract(epoch FROM clock_timestamp())"""
        with self._session() as db:
            def check_session():
                account = one(db, current, (self.client,))
                if not account or account["generation"] != session.generation:
                    raise TradingDisabled("Broker session expired or was replaced")

            check_session()
            step = one(db, """SELECT spec,tag,broker_id FROM order_steps
                              WHERE client_id=%s AND group_id=%s AND seq=%s""",
                       (self.client, group, seq))
            if not step:
                raise ValueError("Unknown order step")
            leg = KiteOption.from_master(step["spec"], instrument)

            def reserve_read():
                with db.transaction():
                    if not reserve(db, self.client, "other", self.clock()):
                        raise TradingDisabled("Broker read rate limit reached")

            result = session.confirm(leg, step["tag"], validity, before_read=reserve_read)
            check_session()
            if step["broker_id"] and result["id"] != step["broker_id"]:
                raise ValueError("Order identity changed after acknowledgement")
            return result

    def reconcile(self):
        with self._session() as db, db.transaction():
            return self._compare_positions(db)

    def _compare_positions(self,db):
        from .store import alert
        rows=db.execute("""SELECT i.contract,sum(i.units) AS units,min(p.symbol) AS symbol FROM inventory i
                        JOIN trade_positions p ON p.id=i.position_id WHERE p.mode=%s GROUP BY i.contract""",(self.execution_mode,)).fetchall()
        expected={r["contract"]:int(r["units"]) for r in rows}
        symbols={r["contract"]:r["symbol"] for r in rows}
        actual=self._positions(db,expected)
        mismatches={}
        for contract in expected.keys()|actual.keys():
            if expected.get(contract,0)==actual.get(contract,0):
                continue
            mismatches[contract]=(expected.get(contract,0),actual.get(contract,0))
            symbol=symbols.get(contract,"*")
            db.execute("""INSERT INTO recon_blocks VALUES (%s,%s,%s,%s,'Broker net mismatch')
                       ON CONFLICT DO NOTHING""",(self.client,symbol,self.execution_mode,self.clock()))
            for pos in db.execute("SELECT * FROM trade_positions WHERE mode=%s AND state<>'CLOSED' AND (symbol=%s OR %s='*')",(self.execution_mode,symbol,symbol)).fetchall():
                alert(db,pos,self.clock(),"Broker net mismatch")
                db.execute("UPDATE order_groups SET state='NEEDS_RECON' WHERE position_id=%s AND state='ACTIVE'",(pos["id"],))
        return mismatches

    def review_exit(self,position,reason):
        from .store import one
        if not reason.strip():
            raise ValueError("A verified broker match and review reason are required")
        with self._session() as db, db.transaction():
            pos=one(db,"SELECT * FROM trade_positions WHERE id=%s",(position,))
            if not pos or pos["state"]!="NEEDS_RECON":
                raise ValueError("Position is not awaiting review")
            # A paper balance cannot establish the actual holdings at Zerodha.
            self._mode(pos["mode"])
            outstanding=db.execute("""SELECT s.* FROM order_steps s JOIN order_groups g ON g.id=s.group_id
                WHERE g.position_id=%s AND s.state IN ('SENDING','REVIEW')""",(position,)).fetchall()
            for row in outstanding:
                matches=self._matches(db,row)
                if len(matches)!=1 or matches[0]["status"] not in {"complete","cancelled","rejected"}:
                    raise ValueError("Unresolved broker order")
                from .store import post_fills
                post_fills(db,pos,row,matches[0])
            if self._compare_positions(db):
                raise ValueError("Broker positions do not match the ledger")
            db.execute("UPDATE trade_positions SET reviewed_rev=rev WHERE id=%s",(position,))
            db.execute("INSERT INTO gateway_events(client_id,position_id,at_time,kind,detail) VALUES (%s,%s,%s,'REVIEWED_EXIT',%s)",
                       (self.client,position,self.clock(),reason))


def kite_connection(key, access):
    from kiteconnect import KiteConnect
    import logging
    logging.getLogger("kiteconnect.connect").disabled = True
    api = KiteConnect(api_key=key, timeout=5, debug=False)
    api.set_access_token(access)
    return api


class KiteAccountGateway(AccountGateway):
    """LIMIT-only transport for a provisioned account worker. The web process has no writer."""

    execution_mode = "live"

    def __init__(self, dsn, client, session, *, lease, master, validity_for, risk_for=None, margin_policy=None, clock=None):
        from datetime import datetime, timezone
        from ..broker.kite import KiteExecutionSession, KiteMarginPolicy
        if (not isinstance(session, KiteExecutionSession) or session.client != client
                or lease is None or lease.client != client or lease.dsn != dsn
                or not callable(validity_for) or (callable(risk_for) == isinstance(margin_policy,KiteMarginPolicy))):
            raise TradingDisabled("Account-bound broker, lease and risk providers are required")
        self.dsn, self.client, self.lease = dsn, client, lease
        self.kite, self.master = session, master
        self.validity_for, self.risk_for = validity_for, risk_for
        self.margin_policy = margin_policy
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def _mode(self, mode):
        flags = server_settings()
        if mode != "live" or not flags.live_trading_enabled or flags.order_type != "LIMIT":
            raise TradingDisabled("Live LIMIT execution is disabled")

    def _current(self, db):
        from hashlib import sha256
        from .store import one
        app_ref = sha256(self.kite.api.api_key.encode()).hexdigest()
        row = one(db, "SELECT execution_session_current(%s,%s,%s) AS ok",
                  (self.client, self.kite.generation, app_ref))
        if not row["ok"]:
            raise TradingDisabled("Execution identity or session is no longer current")

    def _instrument(self, step):
        from ..broker.kite import KiteOption
        row = self.master.get(step["contract"]["key"])
        if row is None:
            raise ValueError("Verified instrument master has no match")
        return KiteOption.from_master(step, row)

    def _verify_quotes(self, steps, operation):
        if server_settings().live_trading_enabled:
            raise TradingDisabled("A verified production market feed is required")

    def _prepare(self, db, steps, operation):
        from ..broker.kite import order_parameters
        self._current(db)
        self._verify_quotes(steps, operation)
        prepared = []
        for step in steps:
            leg = self._instrument(step)
            validity = self.validity_for(operation, step)
            order_parameters(leg, "preview", validity)
            prepared.append(dict(step, kite_validity=validity, kite_instrument=leg.instrument_token))
        return prepared

    def _market(self, db, steps, operation, *, position=None, reviewed_entry=False):
        self._current(db)
        if self.margin_policy is None:
            market = self.risk_for(steps, operation)
        elif operation == "exit":
            from ..broker.paper import MarketSnapshot
            market = MarketSnapshot(self.clock(), {}, Decimal(0), Decimal(0))
        else:
            from .store import one
            held = one(db, "SELECT count(*) AS n FROM trade_positions WHERE mode='live' AND state<>'CLOSED'")["n"]
            legs = [self._instrument(step) for step in steps]
            market = self.margin_policy.preview(self.kite.api, legs, held + int(operation=="enter" and position is None),
                                                self.clock, before_read=lambda:self._reserve_read(db),
                                                entry=operation=="enter" and (position is None or reviewed_entry))
        age = (self.clock() - market.at).total_seconds()
        if not 0 <= age <= 10 or not market.available.is_finite() or market.available < 0:
            raise ValueError("Fresh verified broker risk inputs are required")
        if not market.required.is_finite() or market.required < 0 or (operation == "enter" and (position is None or reviewed_entry) and market.required == 0):
            raise ValueError("Missing or invalid broker basket margin")
        return market

    def _spec(self, step):
        leg = self._instrument(step["spec"])
        if leg.instrument_token != step["spec"].get("kite_instrument"):
            raise ValueError("Instrument identity changed since the order was planned")
        return leg

    def _broker_error(self, db, error):
        if getattr(error, "code", None) in (401, 403):
            db.execute("SELECT reject_execution_session(%s,%s)", (self.client, self.kite.generation))
        # SDK exceptions can contain broker identifiers or request parameters.
        return OSError("Broker request was not confirmed")

    def _send(self, db, step):
        from ..broker.kite import order_parameters
        from .live_checks import ready
        from .store import one
        from engine_v2.runners import fence
        from datetime import date
        from zoneinfo import ZoneInfo
        self._mode("live")
        self._current(db)
        action = one(db, """SELECT g.id,g.instance_id,g.operation,p.mode FROM order_steps s
            JOIN order_groups g ON g.id=s.group_id JOIN trade_positions p ON p.id=g.position_id
            WHERE s.tag=%s AND s.state='SENDING' AND g.state='ACTIVE'""", (step["tag"],))
        if not action or action["mode"] != "live" or not ready(db, self.client, action["instance_id"], action["operation"] == "enter", action["id"]):
            raise TradingDisabled("Live dispatch prerequisites changed")
        fence(db, action["instance_id"], self.lease, action["operation"])
        reconciled = one(db, "SELECT reconciled FROM runner_state WHERE instance_id=%s", (action["instance_id"],))
        if not reconciled or not reconciled["reconciled"]:
            raise TradingDisabled("Runner has not reconciled this lease")
        if self.clock().astimezone(ZoneInfo("Asia/Kolkata")).date() > date.fromisoformat(step["spec"]["contract"]["expiry"]):
            raise TradingDisabled("Contract has expired")
        retry = None
        if action["operation"] == "enter":
            retry = one(db, """SELECT r.*,retry_approval_current(r.group_id) AS approved,i.settings
                                FROM entry_retries r JOIN order_groups g ON g.id=r.group_id JOIN instances i ON i.id=g.instance_id
                                WHERE r.group_id=%s""", (action["id"],))
            if retry:
                from .reviewed_entry import retry_window
                if retry["state"] != "RELEASED" or not retry["approved"] or not retry_window(self.clock(), retry["session_day"], retry["cutoff"]):
                    raise ValueError("Reviewed retry expired or approval changed before submission")
                from .reviewed_entry import remaining_limits
                from .market_guard import RetryQuoteChanged
                from ...run_instances import parse_settings
                steps = db.execute("SELECT * FROM order_steps WHERE group_id=%s ORDER BY seq", (action["id"],)).fetchall()
                fills = db.execute("SELECT * FROM executions WHERE position_id=%s AND mode='live'", (retry["position_id"],)).fetchall()
                limits = remaining_limits(self._retry_snapshot(), steps, fills, parse_settings(retry["settings"]),
                                          self.clock(), retry, sending_seq=step["seq"])
                if any(spec != row["spec"] for spec, row in zip(limits, steps[step["seq"]:], strict=True)):
                    raise RetryQuoteChanged()
        from .market_guard import EntryLimitOutsideQuote, RetryQuoteChanged
        try:
            self._verify_quotes([step["spec"]],action["operation"])
        except EntryLimitOutsideQuote:
            if retry:
                raise RetryQuoteChanged() from None
            raise
        params = order_parameters(self._spec(step), step["tag"], step["spec"]["kite_validity"])
        try:
            return self.kite.api.place_order(**params)
        except Exception as exc:
            raise self._broker_error(db, exc) from None

    def _reserve_read(self, db):
        from .store import reserve
        if not reserve(db, self.client, "other", self.clock()):
            raise ReadBudgetExhausted("Account broker read budget exhausted")

    def _matches(self, db, step):
        self._current(db)
        try:
            record = self.kite.confirm(self._spec(step), step["tag"], step["spec"]["kite_validity"],
                                       before_read=lambda: self._reserve_read(db))
        except ReadBudgetExhausted:
            raise
        except Exception as exc:
            raise self._broker_error(db, exc) from None
        if step["broker_id"] and record["id"] != step["broker_id"]:
            raise ValueError("Broker order identity changed")
        return [record]

    def _positions(self, db, expected):
        self._current(db)
        try:
            self._reserve_read(db)
            orders = self.kite.api.orders()
            self._reserve_read(db)
            rows = self.kite.api.positions()["net"]
        except ReadBudgetExhausted:
            raise
        except Exception as exc:
            raise self._broker_error(db, exc) from None
        if any(row.get("status") not in ("COMPLETE", "CANCELLED", "REJECTED") for row in orders):
            raise ValueError("Working or uncertain broker orders require review")
        positions = {}
        for row in rows:
            quantity = row["quantity"]
            if type(quantity) is not int:
                raise ValueError("Invalid broker net quantity")
            if not quantity:
                continue
            symbol = row["tradingsymbol"]
            qualified = row["exchange"] + ":" + symbol
            key = symbol if symbol in expected else qualified
            if row["exchange"] != "NFO" or row["product"] != "NRML":
                key = row["product"] + ":" + qualified
            if key in positions or (symbol in expected and qualified in expected):
                raise ValueError("Ambiguous contract or product in broker net positions")
            positions[key] = quantity
        return positions
