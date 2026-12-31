BEGIN;
SET LOCAL search_path=desk_v2,pg_catalog;
CREATE TABLE entry_retries (
    group_id uuid PRIMARY KEY, client_id text NOT NULL, position_id uuid NOT NULL,
    position_rev bigint NOT NULL, instance_rev bigint NOT NULL, mode_rev bigint NOT NULL, generation bigint NOT NULL,
    requested_by text NOT NULL, requested_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    session_day date NOT NULL, contracts text[] NOT NULL CHECK(cardinality(contracts)=4),
    units integer NOT NULL CHECK(units>0), credit_floor numeric NOT NULL CHECK(credit_floor>0 AND credit_floor<'Infinity'),
    state text NOT NULL DEFAULT 'WAITING' CHECK(state IN ('WAITING','RELEASED','EXPIRED','HELD','CANCELLED')),
    detail text NOT NULL DEFAULT 'Waiting for verified quotes', prior_block jsonb,
    FOREIGN KEY(client_id,group_id) REFERENCES order_groups(client_id,id),
    FOREIGN KEY(client_id,position_id) REFERENCES trade_positions(client_id,id)
);
ALTER TABLE entry_retries ENABLE ROW LEVEL SECURITY;
CREATE POLICY retry_member_read ON entry_retries FOR SELECT TO desk_runtime USING(member_role(client_id) IS NOT NULL);
CREATE POLICY retry_gateway_scope ON entry_retries TO desk_gateway USING(client_id=current_setting('desk.gateway_account',true));
GRANT SELECT ON entry_retries TO desk_runtime,desk_gateway;
GRANT UPDATE(state,detail) ON entry_retries TO desk_gateway;

CREATE FUNCTION request_entry_retry(acct text, gid uuid, pos_rev bigint, strategy_rev bigint,
    approved_contracts text[], approved_units integer, floor_cash numeric, cancel_request boolean)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,desk_v2,pg_temp AS $$
DECLARE g order_groups; p trade_positions; i instances; a accounts; local_now timestamp;
BEGIN
    IF member_role(acct) IS DISTINCT FROM 'full' THEN RETURN 'blocked'; END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('desk-gateway/'||acct,29));
    SELECT * INTO g FROM order_groups WHERE id=gid AND client_id=acct;
    IF NOT FOUND THEN RETURN 'blocked'; END IF;
    IF cancel_request THEN
        UPDATE entry_retries SET state='CANCELLED', detail='Cancelled by a full member'
            WHERE group_id=gid AND client_id=acct AND state='WAITING';
        IF NOT FOUND THEN RETURN 'conflict'; END IF;
    ELSE
        SELECT * INTO p FROM trade_positions WHERE id=g.position_id AND client_id=acct;
        SELECT * INTO i FROM instances WHERE id=p.instance_id AND client_id=acct;
        SELECT * INTO a FROM accounts WHERE client_id=acct;
        local_now=clock_timestamp() AT TIME ZONE 'Asia/Kolkata';
        IF p.rev IS DISTINCT FROM pos_rev OR i.revision IS DISTINCT FROM strategy_rev THEN RETURN 'conflict'; END IF;
        IF g.operation<>'enter' OR g.state<>'NEEDS_RECON' OR p.mode<>'live' OR p.state<>'NEEDS_RECON'
            OR p.reviewed_rev IS DISTINCT FROM p.rev OR i.strategy<>'iron_condor' OR NOT i.approved_live
            OR NOT i.enabled OR a.mode<>'live' OR (g.created AT TIME ZONE 'Asia/Kolkata')::date<>local_now::date
            OR local_now::time NOT BETWEEN time '09:30' AND time '14:39:59.999999'
            OR NOT EXISTS (SELECT FROM runner_state WHERE instance_id=i.id AND allow_entries)
            OR NOT EXISTS (SELECT FROM gateway_events WHERE client_id=acct AND position_id=p.id AND kind='PARTIAL_ENTRY_REVIEW')
            OR (SELECT array_agg(state ORDER BY seq) FROM order_steps WHERE group_id=gid)
                IS DISTINCT FROM ARRAY['FILLED','NOT_SENT','NOT_SENT','NOT_SENT']
            OR (SELECT array_agg(spec->'contract'->>'key' ORDER BY seq) FROM order_steps WHERE group_id=gid)
                IS DISTINCT FROM approved_contracts
            OR (SELECT array_agg((spec->>'units')::int ORDER BY seq) FROM order_steps WHERE group_id=gid)
                IS DISTINCT FROM ARRAY[approved_units,approved_units,-approved_units,-approved_units]
            OR EXISTS(SELECT FROM order_steps WHERE group_id=gid AND seq>0 AND broker_id IS NOT NULL)
            OR floor_cash IS NULL OR floor_cash<=0 OR floor_cash>='Infinity'::numeric THEN RETURN 'blocked'; END IF;
        INSERT INTO entry_retries(group_id,client_id,position_id,position_rev,instance_rev,mode_rev,generation,
            requested_by,session_day,contracts,units,credit_floor)
            VALUES(gid,acct,p.id,p.rev,i.revision,(SELECT rev FROM mode_settings WHERE client_id=acct),a.generation,current_setting('desk.subject'),local_now::date,
                   approved_contracts,approved_units,floor_cash) ON CONFLICT DO NOTHING;
        IF NOT FOUND THEN RETURN 'conflict'; END IF;
    END IF;
    INSERT INTO gateway_events(client_id,position_id,at_time,kind,detail) VALUES(acct,g.position_id,clock_timestamp(),
        CASE WHEN cancel_request THEN 'RETRY_CANCELLED' ELSE 'RETRY_REQUESTED' END,current_setting('desk.subject'));
    RETURN 'saved';
END $$;

CREATE FUNCTION retry_approval_current(gid uuid) RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER
SET search_path=pg_catalog,desk_v2,pg_temp AS $$
    SELECT EXISTS(SELECT FROM entry_retries r JOIN memberships m ON m.client_id=r.client_id AND m.subject=r.requested_by
        JOIN mode_settings cfg ON cfg.client_id=r.client_id JOIN order_groups g ON g.id=r.group_id
        JOIN instances i ON i.id=g.instance_id JOIN accounts a ON a.client_id=r.client_id
        JOIN runner_state s ON s.instance_id=i.id
        WHERE r.group_id=gid AND r.client_id=worker_account() AND m.role='full' AND cfg.rev=r.mode_rev
        AND i.revision=r.instance_rev AND i.enabled AND i.approved_live AND a.mode='live'
        AND s.allow_entries AND a.generation=r.generation AND r.state IN ('WAITING','RELEASED'))
$$;
REVOKE ALL ON FUNCTION retry_approval_current(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION retry_approval_current(uuid) TO desk_gateway;

-- Archive the exact reviewed hold inside the request. The gateway does this in
-- the same transaction as fresh broker reconciliation and ordinary live admission.
CREATE FUNCTION archive_reviewed_entry_hold(gid uuid) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,desk_v2,pg_temp AS $$
DECLARE acct text=worker_account(); r entry_retries; p trade_positions; b recon_blocks;
BEGIN
    SELECT * INTO r FROM entry_retries WHERE client_id=acct AND group_id=gid AND state='WAITING' FOR UPDATE;
    IF NOT FOUND OR NOT retry_approval_current(gid) THEN RETURN false; END IF;
    SELECT * INTO p FROM trade_positions WHERE client_id=acct AND id=r.position_id FOR UPDATE;
    IF p.state<>'NEEDS_RECON' OR p.reviewed_rev IS DISTINCT FROM r.position_rev OR p.rev<>r.position_rev
        OR NOT EXISTS(SELECT FROM order_groups WHERE id=gid AND position_id=p.id AND operation='enter' AND state='NEEDS_RECON')
        OR EXISTS(SELECT FROM trade_positions WHERE client_id=acct AND mode='live' AND id<>p.id AND state='NEEDS_RECON')
        OR EXISTS(SELECT FROM recon_blocks WHERE client_id=acct AND mode='live' AND symbol<>p.symbol)
        THEN RETURN false; END IF;
    SELECT * INTO b FROM recon_blocks WHERE client_id=acct AND symbol=p.symbol AND mode='live' FOR UPDATE;
    IF NOT FOUND OR NOT EXISTS(SELECT FROM gateway_events e WHERE e.client_id=acct AND e.position_id=p.id
        AND e.kind='PARTIAL_ENTRY_REVIEW' AND e.at_time>=b.opened AND e.at_time<=r.requested_at)
        THEN RETURN false; END IF;
    UPDATE entry_retries SET prior_block=to_jsonb(b),state='RELEASED',detail='Verified and returned to order gateway'
        WHERE group_id=gid;
    DELETE FROM recon_blocks WHERE client_id=acct AND symbol=p.symbol AND mode='live';
    RETURN true;
END $$;
-- A standalone call cannot clear a hold. The reactivation, all three READY steps,
-- and a fresh account match must commit together with the archived block.
CREATE FUNCTION verify_retry_release() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path=pg_catalog,desk_v2,pg_temp AS $$
BEGIN
    IF NEW.state='RELEASED' AND OLD.state IS DISTINCT FROM NEW.state THEN
        IF NEW.prior_block IS NULL OR NOT EXISTS(SELECT FROM order_groups g JOIN trade_positions p ON p.id=g.position_id
            JOIN mode_settings m ON m.client_id=g.client_id
            WHERE g.id=NEW.group_id AND g.client_id=NEW.client_id AND p.id=NEW.position_id
              AND g.operation='enter' AND g.state='ACTIVE' AND p.state='ENTERING' AND p.rev=NEW.position_rev+1
              AND p.reviewed_rev IS NULL AND m.matched>=transaction_timestamp()
              AND (SELECT array_agg(state ORDER BY seq) FROM order_steps WHERE group_id=g.id)
                    =ARRAY['FILLED','READY','READY','READY']
              AND NOT EXISTS(SELECT FROM recon_blocks WHERE client_id=g.client_id AND mode='live')
              AND EXISTS(SELECT FROM gateway_events WHERE client_id=g.client_id AND position_id=p.id
                   AND kind='REVIEWED_ENTRY_RESUMED' AND at_time>=transaction_timestamp()))
        THEN RAISE EXCEPTION 'Incomplete reviewed entry release'; END IF;
    END IF;
    RETURN NULL;
END $$;
CREATE CONSTRAINT TRIGGER verified_retry_release AFTER UPDATE ON entry_retries
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION verify_retry_release();
REVOKE ALL ON FUNCTION verify_retry_release() FROM PUBLIC;
REVOKE ALL ON FUNCTION request_entry_retry(text,uuid,bigint,bigint,text[],integer,numeric,boolean),archive_reviewed_entry_hold(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION request_entry_retry(text,uuid,bigint,bigint,text[],integer,numeric,boolean) TO desk_runtime;
GRANT EXECUTE ON FUNCTION archive_reviewed_entry_hold(uuid) TO desk_gateway;
COMMIT;
