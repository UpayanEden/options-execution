BEGIN;
SET LOCAL search_path=desk_v2,pg_catalog;
ALTER TABLE entry_retries ADD COLUMN fixed_strikes_by text, ADD COLUMN fixed_strikes_at timestamptz,
    ADD CONSTRAINT retry_fixed_approval CHECK ((fixed_strikes_by IS NULL)=(fixed_strikes_at IS NULL));

CREATE FUNCTION approve_fixed_retry(acct text,gid uuid,position_revision bigint,instance_revision bigint,
    original_contracts text[],original_units integer,original_floor numeric,original_cutoff time)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,desk_v2,pg_temp AS $$
DECLARE r entry_retries; local_now timestamp; actor text=current_setting('desk.subject',true);
BEGIN
    IF member_role(acct) IS DISTINCT FROM 'full' THEN RETURN 'blocked'; END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('desk-gateway/'||acct,29));
    SELECT * INTO r FROM entry_retries WHERE group_id=gid AND client_id=acct FOR UPDATE;
    IF NOT FOUND THEN RETURN 'blocked'; END IF;
    IF r.state<>'WAITING' OR r.prior_block IS NOT NULL OR r.fixed_strikes_by IS NOT NULL
        OR r.position_rev IS DISTINCT FROM position_revision OR r.instance_rev IS DISTINCT FROM instance_revision
        OR r.units IS DISTINCT FROM original_units OR r.credit_floor IS DISTINCT FROM original_floor
        OR r.contracts IS DISTINCT FROM original_contracts OR r.cutoff IS DISTINCT FROM original_cutoff
        THEN RETURN 'conflict'; END IF;
    local_now=clock_timestamp() AT TIME ZONE 'Asia/Kolkata';
    IF local_now::date<>r.session_day OR local_now::time<time '09:30' OR local_now::time>=r.cutoff
        OR NOT EXISTS(SELECT FROM accounts a JOIN mode_settings cfg USING(client_id)
            JOIN order_groups g ON g.client_id=a.client_id AND g.id=gid
            JOIN instances i ON i.id=g.instance_id JOIN runner_state s ON s.instance_id=i.id
            JOIN trade_positions p ON p.id=g.position_id JOIN memberships m ON m.client_id=a.client_id AND m.subject=r.requested_by
            WHERE a.client_id=acct AND a.generation=r.generation AND a.mode='live' AND cfg.rev=r.mode_rev AND m.role='full'
              AND (r.extended_by IS NULL OR EXISTS(SELECT FROM memberships x WHERE x.client_id=acct AND x.subject=r.extended_by AND x.role='full'))
              AND i.strategy='iron_condor' AND i.revision=r.instance_rev AND i.approved_live AND i.enabled AND s.allow_entries
              AND p.id=r.position_id AND p.rev=r.position_rev AND p.reviewed_rev=p.rev AND g.operation='enter'
              AND p.mode='live' AND p.state='NEEDS_RECON' AND g.state='NEEDS_RECON'
              AND EXISTS(SELECT FROM recon_blocks b WHERE b.client_id=acct AND b.symbol=p.symbol AND b.mode='live'))
        OR (SELECT array_agg(state ORDER BY seq) FROM order_steps WHERE group_id=gid)
            IS DISTINCT FROM ARRAY['FILLED','NOT_SENT','NOT_SENT','NOT_SENT']
        OR (SELECT array_agg(spec->'contract'->>'key' ORDER BY seq) FROM order_steps WHERE group_id=gid)
            IS DISTINCT FROM r.contracts
        OR EXISTS(SELECT FROM order_steps WHERE group_id=gid AND seq>0 AND broker_id IS NOT NULL)
        THEN RETURN 'blocked'; END IF;
    UPDATE entry_retries SET fixed_strikes_by=actor,fixed_strikes_at=clock_timestamp(),
        detail='Waiting for fresh quotes, available size and minimum credit on the original contracts' WHERE group_id=gid;
    INSERT INTO gateway_events(client_id,position_id,at_time,kind,detail) VALUES(acct,r.position_id,clock_timestamp(),
        'FIXED_RETRY_APPROVED',actor||' authorized repricing only the saved contracts through '||r.cutoff::text||' IST.');
    RETURN 'saved';
END $$;
REVOKE ALL ON FUNCTION approve_fixed_retry(text,uuid,bigint,bigint,text[],integer,numeric,time) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION approve_fixed_retry(text,uuid,bigint,bigint,text[],integer,numeric,time) TO desk_runtime;

CREATE OR REPLACE FUNCTION retry_approval_current(gid uuid) RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER
SET search_path=pg_catalog,desk_v2,pg_temp AS $$
    SELECT EXISTS(SELECT FROM entry_retries r JOIN memberships m ON m.client_id=r.client_id AND m.subject=r.requested_by
        JOIN mode_settings cfg ON cfg.client_id=r.client_id JOIN order_groups g ON g.id=r.group_id
        JOIN instances i ON i.id=g.instance_id JOIN accounts a ON a.client_id=r.client_id
        JOIN runner_state s ON s.instance_id=i.id
        WHERE r.group_id=gid AND r.client_id=worker_account() AND m.role='full' AND cfg.rev=r.mode_rev
        AND (r.extended_by IS NULL OR EXISTS(SELECT FROM memberships x WHERE x.client_id=r.client_id
             AND x.subject=r.extended_by AND x.role='full'))
        AND (r.fixed_strikes_by IS NULL OR EXISTS(SELECT FROM memberships x WHERE x.client_id=r.client_id
             AND x.subject=r.fixed_strikes_by AND x.role='full'))
        AND i.revision=r.instance_rev AND i.enabled AND i.approved_live AND a.mode='live'
        AND s.allow_entries AND a.generation=r.generation AND r.state IN ('WAITING','RELEASED'))
$$;
COMMIT;
