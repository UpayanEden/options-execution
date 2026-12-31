BEGIN;
SET LOCAL search_path=desk_v2,pg_catalog;
CREATE FUNCTION feed_targets() RETURNS TABLE(symbol text,expiry date) LANGUAGE sql STABLE SECURITY DEFINER
 SET search_path=pg_catalog,desk_v2,pg_temp AS $$
 SELECT DISTINCT t.symbol,(i.settings->>'pinned')::date FROM instances i JOIN feed_principals f USING(client_id)
 CROSS JOIN LATERAL unnest(i.symbols) t(symbol)
 WHERE f.db_identity=session_user AND i.strategy IN ('iron_condor','condor') AND i.settings->>'pinned' IS NOT NULL
 UNION SELECT DISTINCT p.symbol,(v.spec->>'expiry')::date FROM inventory v
 JOIN trade_positions p ON (p.client_id,p.id)=(v.client_id,v.position_id) JOIN feed_principals f ON f.client_id=p.client_id
 WHERE f.db_identity=session_user AND v.units<>0 AND p.state<>'CLOSED' AND v.spec->>'expiry' IS NOT NULL
$$;
REVOKE ALL ON FUNCTION feed_targets() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION feed_targets() TO desk_feed;
COMMIT;
