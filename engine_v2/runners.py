"""Account-scoped process leases and supervisor. PostgreSQL time controls every lease."""
from uuid import uuid4

from .core.orders.store import account_session, one


class LeaseLost(PermissionError):
    pass


def fence(db, instance, lease, operation=None):
    state = one(db, """SELECT *, expires>clock_timestamp() AS current
                       FROM runner_state WHERE instance_id=%s""", (instance,))
    if state is None and lease is None:
        return  # Standalone paper gateway, before a runner claims this instance.
    if (not state or not lease or lease.instance != instance or state["holder"] != lease.holder
            or state["epoch"] != lease.epoch or not state["current"]):
        raise LeaseLost("Runner lease has expired or changed owner")
    if operation == "enter" and (not state["allow_entries"] or not state["reconciled"]):
        raise ValueError("New entries are stopped pending restart, reconciliation or operator approval")


class Lease:
    def __init__(self, dsn, client, instance, seconds=15):
        if not 1 <= seconds <= 120:
            raise ValueError("Invalid lease length")
        self.dsn, self.client, self.instance = dsn, client, instance
        self.holder, self.seconds, self.epoch = uuid4(), seconds, None

    def acquire(self):
        with account_session(self.dsn,self.client) as db, db.transaction():
            db.execute("""INSERT INTO runner_state(client_id,instance_id) VALUES(%s,%s)
                          ON CONFLICT DO NOTHING""",(self.client,self.instance))
            row=one(db,"""UPDATE runner_state SET epoch=epoch+1,holder=%s,reconciled=false,
                       expires=clock_timestamp()+%s*interval '1 second',heartbeat=clock_timestamp(),health='RECOVERING'
                       WHERE instance_id=%s AND (holder IS NULL OR expires<=clock_timestamp())
                       RETURNING epoch""",(self.holder,self.seconds,self.instance))
            if row:
                self.epoch=row["epoch"]
            return bool(row)

    def heartbeat(self):
        with account_session(self.dsn,self.client) as db:
            result=db.execute("""UPDATE runner_state SET heartbeat=clock_timestamp(),
                    expires=clock_timestamp()+%s*interval '1 second'
                    WHERE instance_id=%s AND holder=%s AND epoch=%s AND expires>clock_timestamp()""",
                    (self.seconds,self.instance,self.holder,self.epoch))
            return result.rowcount==1

    def recovered(self, gateway, live_gateway=None):
        from engine_v2.core.orders.gateway import ReadBudgetExhausted
        if gateway.lease is not self or gateway.execution_mode != "paper":
            raise LeaseLost("Recovery requires the owning paper gateway")
        if live_gateway and (live_gateway.lease is not self or live_gateway.execution_mode != "live"):
            raise LeaseLost("Recovery requires the owning execution gateway")
        with account_session(self.dsn,self.client) as db, db.transaction():
            fence(db,self.instance,self)
            paper_mismatch = gateway._compare_positions(db)
            state = one(db, """SELECT (a.mode='live' AND i.approved_live) OR EXISTS
                (SELECT FROM trade_positions p WHERE p.client_id=a.client_id AND p.mode='live'
                 AND p.state<>'CLOSED') AS requires_live
                FROM instances i JOIN accounts a ON a.client_id=i.client_id WHERE i.id=%s""",
                        (self.instance,))
            ready = not paper_mismatch
            if state["requires_live"]:
                try:
                    ready = bool(live_gateway) and not live_gateway._compare_positions(db) and ready
                except (OSError, ValueError, KeyError, TypeError, ReadBudgetExhausted):
                    ready = False
            pending = one(db, """SELECT 1 FROM trade_positions p WHERE p.instance_id=%s
                AND (p.state='NEEDS_RECON' OR (p.state IN ('ENTERING','SHIFTING','EXITING') AND NOT EXISTS (
                  SELECT FROM order_groups g WHERE g.position_id=p.id AND g.state='ACTIVE'
                  AND EXISTS(SELECT FROM order_steps s WHERE s.group_id=g.id)
                  AND NOT EXISTS(SELECT FROM order_steps s WHERE s.group_id=g.id AND s.state NOT IN ('READY','FILLED')))))
                LIMIT 1""",(self.instance,))
            ready = ready and not pending
            db.execute("""UPDATE runner_state SET reconciled=%s,health=CASE WHEN NOT %s THEN 'NEEDS_RECON'
                        WHEN allow_entries THEN 'RUNNING' ELSE 'MANAGING' END WHERE instance_id=%s""",
                       (ready,ready,self.instance))
            return ready

    def release(self):
        with account_session(self.dsn,self.client) as db:
            db.execute("""UPDATE runner_state SET holder=NULL,expires=NULL,reconciled=false,health='STOPPED'
                          WHERE instance_id=%s AND holder=%s AND epoch=%s""",(self.instance,self.holder,self.epoch))


def request_stop(dsn,client,instance):
    with account_session(dsn,client) as db, db.transaction():
        open_pos=one(db,"SELECT 1 FROM trade_positions WHERE instance_id=%s AND state<>'CLOSED' LIMIT 1",(instance,))
        health="MANAGING" if open_pos else "STOPPED"
        changed=db.execute("""UPDATE runner_state SET allow_entries=false,health=%s
                              WHERE instance_id=%s""",(health,instance))
        if not changed.rowcount:
            raise ValueError("Unknown runner")
        return health


def supervise(children, desired, factory):
    """A dead child can be replaced without signalling any healthy sibling."""
    for instance in desired:
        previous=children.get(instance)
        if previous and previous.is_alive():
            continue
        if previous:
            previous.join()
        process=factory(instance)
        process.start()
        children[instance]=process
