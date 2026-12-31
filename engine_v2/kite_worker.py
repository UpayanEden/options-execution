"""Provision the production gateway for an account-bound worker process."""
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
import json
import os

from .core.broker.kite import KiteExecutionSession, KiteMarginPolicy
from .core.orders.gateway import KiteAccountGateway, ReadBudgetExhausted, kite_connection
from .core.orders.store import account_session, one, reserve


def account_for_worker(dsn):
    import psycopg
    with psycopg.connect(dsn) as db:
        bound, client = db.execute("""SELECT pg_has_role(session_user,'desk_bound_worker','MEMBER'),
                                        desk_v2.worker_account()""").fetchone()
        if not bound or not client:
            raise ValueError("No bound trading account")
        return client


def index_options(rows):
    master = {}
    for row in rows:
        if row["exchange"] != "NFO" or row["segment"] != "NFO-OPT" or row["instrument_type"] not in ("PE", "CE"):
            continue
        symbol = row["tradingsymbol"]
        if not symbol or symbol in master:
            raise ValueError("Ambiguous instrument master")
        master[symbol] = master["NFO:" + symbol] = row
    if not master:
        raise ValueError("Option instrument master unavailable")
    return master


class ProductionKiteGateway(KiteAccountGateway):
    def __init__(self, lease, session, master, policy):
        super().__init__(lease.dsn, lease.client, session, lease=lease, master=master,
                         validity_for=lambda operation, step: "DAY", margin_policy=policy)

    def _compare_positions(self, db):
        matched = False
        try:
            mismatches = super()._compare_positions(db)
            matched = not mismatches
            return mismatches
        finally:
            key_ref = sha256(self.kite.api.api_key.encode()).hexdigest()
            db.execute("SELECT worker_record_match(%s,%s,%s)", (self.kite.generation,key_ref,matched))


def build_gateway(lease):
    from cryptography.fernet import Fernet
    now = lambda: datetime.now(timezone.utc)
    with account_session(lease.dsn, lease.client) as db:
        bound = one(db, "SELECT * FROM execution_connection()")
        if not bound or bound["client_id"] != lease.client:
            raise ValueError("The worker requires a current session and exclusive authority")
        generation = bound["generation"]
        keyring = Fernet(os.environ["BROKER_KEY"].encode())
        key, _ = json.loads(keyring.decrypt(bound["credentials"]))
        api = kite_connection(key, keyring.decrypt(bound["token"]).decode())
        if os.environ.get("DESK_FILL_ACCOUNTING") != "actual-charges-pending":
            raise ValueError("Fill accounting policy is not configured")
        policy = KiteMarginPolicy(Decimal(os.environ["DESK_MIN_FREE_FRACTION"]),
                                  Decimal(os.environ["DESK_SHIFT_RESERVE"]))
        def charge_evidence(order_id, trades):
            # Live trade prints contain prices and quantities. Actual charges
            # arrive later and may be attributed only with independent evidence.
            return {trade["trade_id"]: None for trade in trades}
        def permit():
            if not reserve(db, lease.client, "other", now()):
                raise ReadBudgetExhausted("Account read budget exhausted")
        try:
            permit()
            session = KiteExecutionSession(api, lease.client, generation, charge_evidence)
            permit()
            master = index_options(api.instruments("NFO"))
        except Exception as exc:
            if getattr(exc, "code", None) in (401, 403):
                db.execute("SELECT reject_execution_session(%s,%s)", (lease.client,generation))
            raise ValueError("Execution session or master unavailable") from None
        return ProductionKiteGateway(lease, session, master, policy)
