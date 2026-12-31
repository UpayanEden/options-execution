BEGIN;
SET LOCAL search_path=desk_v2,pg_catalog;
CREATE FUNCTION observe_flat_cutover() RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER
 SET search_path=pg_catalog,desk_v2,pg_temp AS $$
DECLARE target text=worker_account(); stamp timestamptz;
BEGIN
 IF target IS NULL THEN RETURN false; END IF;
 -- Only for the empty-account cutover. Open positions require actual broker-to-ledger reconciliation.
 SELECT least(m.asof::timestamptz,j.updated::timestamptz) INTO stamp FROM accounts a
   JOIN mode_settings s USING(client_id) JOIN desk_monitor m ON m.client=a.client_id
   JOIN desk_sync j ON j.client=a.client_id
 WHERE a.client_id=target AND a.mode='paper' AND s.v1_fenced IS NOT NULL AND s.ip_checked IS NOT NULL
   AND execution_session_current(target,a.generation,a.app_ref)
   AND (s.session_rejected IS NULL OR s.session_rejected<a.renewed_at)
   AND m.problem='' AND j.problem='' AND m.owner=a.owner AND j.owner=a.owner
   AND m.asof::timestamptz BETWEEN now()-interval '60 seconds' AND now()
   AND j.updated::timestamptz BETWEEN now()-interval '60 seconds' AND now()
   AND least(m.asof::timestamptz,j.updated::timestamptz)>greatest(s.v1_fenced,a.renewed_at)
   AND jsonb_typeof(m.data::jsonb->'positions')='array' AND NOT EXISTS
     (SELECT FROM jsonb_array_elements(m.data::jsonb->'positions') q WHERE (q->>'quantity')::integer IS DISTINCT FROM 0)
   AND NOT EXISTS(SELECT FROM desk_order o WHERE o.client=target AND o.day=(now() AT TIME ZONE 'Asia/Kolkata')::date::text
      AND coalesce(o.status,'') NOT IN ('COMPLETE','REJECTED','CANCELLED'))
   AND NOT EXISTS(SELECT FROM trade_positions p WHERE p.client_id=target AND p.mode='live' AND p.state<>'CLOSED')
   AND NOT EXISTS(SELECT FROM recon_blocks b WHERE b.client_id=target AND b.mode='live')
   AND NOT EXISTS(SELECT FROM inventory i JOIN trade_positions p ON p.id=i.position_id
      WHERE i.client_id=target AND p.mode='live' AND i.units<>0);
 UPDATE mode_settings s SET matched=stamp FROM accounts a
 WHERE a.client_id=target AND a.mode='paper' AND s.client_id=target AND s.v1_fenced IS NOT NULL
   AND s.matched IS DISTINCT FROM stamp AND NOT EXISTS
     (SELECT FROM trade_positions p WHERE p.client_id=target AND p.mode='live' AND p.state<>'CLOSED');
 RETURN stamp IS NOT NULL;
END $$;
REVOKE ALL ON FUNCTION observe_flat_cutover() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION observe_flat_cutover() TO desk_gateway;
COMMIT;
