"""Resume exactly one reviewed partial entry through the normal account gateway."""
from datetime import datetime
from decimal import Decimal


from .live_checks import ready
from .plan import check_protection
from .reviewed_entry import RetryMarketCondition, retry_prices, retry_window
from .store import check_risk, inventory, one
from ...runners import fence


def verify_broker_evidence(steps, fills, orders, confirmation):
    first = steps[0]
    held = first["spec"]["contract"]["key"]
    names = {s["spec"]["contract"]["key"].removeprefix("NFO:") for s in steps}
    tags = {s["tag"] for s in steps}
    for order in orders:
        if order["status"] not in ("COMPLETE", "CANCELLED", "REJECTED"):
            raise ValueError("A broker order is still working or uncertain")
    related = [o for o in orders if o["tradingsymbol"] in names or o.get("tag") in tags]
    if (len(related) != 1 or related[0]["order_id"] != first["broker_id"]
            or related[0].get("tag") != first["tag"] or related[0]["status"] != "COMPLETE"
            or related[0]["tradingsymbol"] != held.removeprefix("NFO:")
            or (confirmation["id"], confirmation["tag"], confirmation["contract"], confirmation["units"],
                confirmation["status"]) != (first["broker_id"], first["tag"], held, first["spec"]["units"], "complete")):
        raise ValueError("Broker history differs from the reviewed entry")
    saved = sorted((f["broker_id"], f["trade_id"], f["units"], f["price"], f["at_time"]) for f in fills)
    actual = sorted((confirmation["id"], f["id"], f["units"], Decimal(f["price"]), datetime.fromisoformat(f["at"]))
                    for f in confirmation["fills"])
    if not actual or actual != saved:
        raise ValueError("Broker fills differ from the reviewed ledger")


def set_status(db, group, state, detail):
    db.execute("""UPDATE entry_retries SET state=%s,detail=%s WHERE group_id=%s AND state='WAITING'
                  AND (state,detail) IS DISTINCT FROM (%s,%s)""", (state, detail, group, state, detail))


def poll_reviewed_retry(gateway, snapshot):
    from psycopg.types.json import Jsonb
    from ...run_instances import parse_settings
    from .gateway import ReadBudgetExhausted
    with gateway._session() as db, db.transaction():
        fence(db, gateway.lease.instance, gateway.lease)
        row = one(db, """SELECT r.*,p.symbol,p.reviewed_rev,p.rev,p.state AS position_state,
            i.settings,i.symbols,i.entry_lots,g.payload,g.state AS group_state,
            i.revision,i.approved_live,i.enabled,a.mode,s.allow_entries,
            retry_approval_current(r.group_id) AS member_ok
            FROM entry_retries r JOIN order_groups g ON g.id=r.group_id JOIN trade_positions p ON p.id=r.position_id
            JOIN instances i ON i.id=g.instance_id JOIN accounts a ON a.client_id=r.client_id
            JOIN runner_state s ON s.instance_id=i.id WHERE g.instance_id=%s AND r.state='WAITING'
            ORDER BY r.requested_at LIMIT 1 FOR UPDATE OF r""", (gateway.lease.instance,))
        if not row:
            return
        group = row["group_id"]
        if not retry_window(gateway.clock(), row["session_day"], row["cutoff"]):
            set_status(db, group, "EXPIRED", "Entry window ended")
            return
        if (not row["member_ok"] or not row["enabled"] or not row["allow_entries"] or not row["approved_live"]
                or row["mode"] != "live" or row["position_state"] != "NEEDS_RECON" or row["group_state"] != "NEEDS_RECON"
                or row["reviewed_rev"] != row["position_rev"] or row["rev"] != row["position_rev"]
                or row["revision"] != row["instance_rev"] or row["generation"] != gateway.kite.generation
                or row["symbol"] not in row["symbols"]):
            set_status(db, group, "HELD", "Account, approval, review or strategy changed")
            return
        steps = db.execute("SELECT * FROM order_steps WHERE group_id=%s ORDER BY seq", (group,)).fetchall()
        fills = db.execute("SELECT * FROM executions WHERE position_id=%s AND mode='live'", (row["position_id"],)).fetchall()
        if ([s["state"] for s in steps] != ["FILLED", "NOT_SENT", "NOT_SENT", "NOT_SENT"]
                or any(s["broker_id"] is not None for s in steps[1:])
                or not steps[0]["broker_id"] or [s["spec"] for s in steps] != row["payload"]["steps"]
                or any(s["spec"]["contract"]["lot"] * row["entry_lots"].get(row["symbol"], 0) != row["units"] for s in steps)):
            set_status(db, group, "HELD", "Saved order intent or quantity changed")
            return
        try:
            rest, gross = retry_prices(snapshot, steps, fills, parse_settings(row["settings"]), gateway.clock(),
                                       units=row["units"], credit_floor=row["credit_floor"],
                                       session_day=row["session_day"], contracts=row["contracts"], cutoff=row["cutoff"],
                                       fixed_strikes=row["fixed_strikes_by"] is not None)
        except RetryMarketCondition as reason:
            set_status(db, group, "WAITING", str(reason))
            return
        except (ValueError, KeyError, ArithmeticError, TypeError):
            detail = ("Waiting for fresh quotes, available size and minimum credit on the original contracts"
                      if row["fixed_strikes_by"] is not None else "Waiting for approved strikes, fresh depth and minimum credit")
            set_status(db, group, "WAITING", detail)
            return
        stage = "session and inventory"
        try:
            gateway._mode("live")
            gateway._current(db)
            book = inventory(db, row["position_id"])
            if {key: qty for key, (_, qty) in book.items()} != {row["contracts"][0]: row["units"]}:
                raise ValueError("Held inventory changed")
            for spec in rest:
                c = spec["contract"]
                book[c["key"]] = c, spec["units"]
                check_protection(book)
            stage = "broker order and fill evidence"
            gateway._reserve_read(db)
            try:
                orders = gateway.kite.api.orders()
            except Exception as error:
                raise gateway._broker_error(db, error) from None
            matches = gateway._matches(db, steps[0])
            if len(matches) != 1:
                raise ValueError("Ambiguous order")
            verify_broker_evidence(steps, fills, orders, matches[0])
            if one(db, """SELECT 1 FROM order_groups g JOIN trade_positions p ON p.id=g.position_id
                          WHERE g.state='ACTIVE' AND p.mode='live' LIMIT 1"""):
                raise ValueError("Another live operation is pending")
            stage = "margin and risk"
            market = gateway._market(db, rest, "enter", position=row["position_id"], reviewed_entry=True)
            check_risk(db, gateway.client, "live", "enter", row["position_id"], market, gateway.clock())
            stage = "reviewed hold"
            with db.transaction():
                if not one(db, "SELECT archive_reviewed_entry_hold(%s) AS ok", (group,))["ok"]:
                    raise ValueError("Hold differs from the reviewed incident")
                payload = dict(row["payload"], steps=[steps[0]["spec"], *rest])
                for seq, spec in enumerate(rest, start=1):
                    changed = db.execute("""UPDATE order_steps SET state='READY',spec=%s
                        WHERE group_id=%s AND seq=%s AND state='NOT_SENT' AND broker_id IS NULL""",
                                         (Jsonb(spec), group, seq))
                    if changed.rowcount != 1:
                        raise ValueError("Step changed")
                db.execute("UPDATE order_groups SET state='ACTIVE',payload=%s WHERE id=%s", (Jsonb(payload), group))
                db.execute("""UPDATE trade_positions SET state='ENTERING',reviewed_rev=NULL,rev=rev+1,
                    margin=greatest(margin,%s) WHERE id=%s""", (market.required, row["position_id"]))
                stage = "live admission"
                if gateway._compare_positions(db) or not ready(db, gateway.client, gateway.lease.instance, True, group):
                    raise ValueError("Live admission requires a fresh broker match")
                fence(db, gateway.lease.instance, gateway.lease)
                if not retry_window(gateway.clock(), row["session_day"], row["cutoff"]):
                    raise ValueError("Entry window ended")
                db.execute("""INSERT INTO gateway_events(client_id,position_id,at_time,kind,detail)
                    VALUES (%s,%s,clock_timestamp(),'REVIEWED_ENTRY_RESUMED',%s)""",
                           (gateway.client, row["position_id"], f"Three original legs released at limits. Gross floor {row['credit_floor']}. Projected {gross}."))
        except ReadBudgetExhausted:
            set_status(db, group, "WAITING", "Waiting for broker read budget")
        except (ValueError, KeyError, OSError, ArithmeticError, TypeError, PermissionError):
            set_status(db, group, "HELD", f"Review required for {stage}")


def refresh_released_limits(gateway, db, group, pos, step):
    """Keep the journaled limits and the payload identical before normal gateway dispatch."""
    from psycopg.types.json import Jsonb
    from ...run_instances import parse_settings
    from .reviewed_entry import remaining_limits
    terms = one(db, """SELECT r.*,retry_approval_current(r.group_id) AS approved,i.settings FROM entry_retries r
        JOIN instances i ON i.id=%s WHERE r.group_id=%s""", (group["instance_id"], group["id"]))
    if not terms:
        return None
    if terms["state"] != "RELEASED" or not terms["approved"] or not retry_window(gateway.clock(), terms["session_day"], terms["cutoff"]):
        return gateway._block(db, pos, group["id"], "Reviewed retry window or approval ended")
    steps = db.execute("SELECT * FROM order_steps WHERE group_id=%s ORDER BY seq", (group["id"],)).fetchall()
    fills = db.execute("SELECT * FROM executions WHERE position_id=%s AND mode='live'", (pos["id"],)).fetchall()
    try:
        rest = remaining_limits(gateway._retry_snapshot(), steps, fills, parse_settings(terms["settings"]), gateway.clock(), terms)
    except (ValueError, TypeError, KeyError, ArithmeticError, OSError):
        return "WAIT_RETRY_MARKET"
    seq = step["seq"]
    payload = dict(group["payload"], steps=[s["spec"] for s in steps[:seq]] + rest)
    with db.transaction():
        for index, spec in enumerate(rest, seq):
            changed = db.execute("""UPDATE order_steps SET spec=%s WHERE seq=%s AND group_id=%s
                             AND state='READY' AND broker_id IS NULL""", (Jsonb(spec), index, group["id"]))
            if changed.rowcount != 1:
                raise ValueError("Retry order state changed")
        db.execute("UPDATE order_groups SET payload=%s WHERE id=%s", (Jsonb(payload), group["id"]))
    group["payload"], step["spec"] = payload, rest[0]
    group["reviewed_entry"] = True
    return None
