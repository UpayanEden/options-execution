BEGIN;
SET LOCAL search_path=desk_v2,pg_catalog;
CREATE OR REPLACE FUNCTION worker_record_match(observed bigint,key_ref text,success boolean) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,desk_v2,pg_temp AS $$
DECLARE target text=worker_account();
BEGIN
 IF NOT execution_session_current(target,observed,key_ref) THEN RETURN false; END IF;
 UPDATE mode_settings SET matched=CASE WHEN success AND v1_fenced IS NOT NULL
     AND NOT EXISTS(SELECT FROM recon_blocks WHERE client_id=target AND mode='live')
     AND NOT EXISTS(SELECT FROM trade_positions WHERE client_id=target AND mode='live' AND state='NEEDS_RECON')
     AND NOT EXISTS(SELECT FROM order_steps o JOIN order_groups g ON g.id=o.group_id JOIN trade_positions p ON p.id=g.position_id
       WHERE p.client_id=target AND p.mode='live' AND g.state='ACTIVE' AND o.state NOT IN ('READY','FILLED'))
     THEN clock_timestamp() END WHERE client_id=target;
 RETURN FOUND;
END $$;
COMMIT;
