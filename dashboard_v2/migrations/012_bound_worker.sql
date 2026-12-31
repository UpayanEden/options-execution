BEGIN;
SET LOCAL search_path=desk_v2,pg_catalog;
DO $$ BEGIN
 IF NOT EXISTS(SELECT FROM pg_roles WHERE rolname='desk_bound_worker') THEN
   CREATE ROLE desk_bound_worker NOLOGIN;
 END IF;
END $$;
GRANT desk_gateway TO desk_bound_worker;
CREATE FUNCTION worker_account() RETURNS text LANGUAGE sql STABLE SECURITY DEFINER
SET search_path=pg_catalog,desk_v2,pg_temp AS $$
 SELECT client_id FROM execution_principals WHERE db_identity=session_user
$$;
CREATE FUNCTION execution_connection() RETURNS TABLE(client_id text,generation bigint,credentials bytea,token bytea)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,desk_v2,pg_temp AS $$
 SELECT a.client_id,a.generation,a.credentials,a.token FROM accounts a JOIN mode_settings s USING(client_id)
 WHERE a.client_id=worker_account() AND s.v1_fenced IS NOT NULL AND s.ip_checked IS NOT NULL
   AND execution_session_current(a.client_id,a.generation,a.app_ref)
   AND (s.session_rejected IS NULL OR s.session_rejected<a.renewed_at)
$$;
CREATE FUNCTION worker_record_match(observed bigint, key_ref text, success boolean) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,desk_v2,pg_temp AS $$
DECLARE target text=worker_account();
BEGIN
 IF NOT execution_session_current(target,observed,key_ref) THEN RETURN false; END IF;
 UPDATE mode_settings SET matched=CASE WHEN success AND v1_fenced IS NOT NULL AND
  NOT EXISTS(SELECT FROM recon_blocks WHERE client_id=target AND mode='live') AND
  NOT EXISTS(SELECT FROM trade_positions WHERE client_id=target AND mode='live'
             AND state NOT IN ('CLOSED','OPEN','SIDE_FLAT')) THEN clock_timestamp() END
 WHERE client_id=target;
 RETURN FOUND;
END $$;
REVOKE ALL ON FUNCTION worker_account(),execution_connection(),worker_record_match(bigint,text,boolean) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION worker_account(),execution_connection(),worker_record_match(bigint,text,boolean) TO desk_gateway;
-- The account setting still scopes each transaction. A dedicated worker login cannot switch
-- accounts merely by changing that setting, including after SET ROLE desk_gateway.
DO $$ DECLARE t record;
BEGIN
 FOR t IN SELECT DISTINCT tablename FROM pg_policies WHERE schemaname='desk_v2' AND 'desk_gateway' = ANY(roles)
 LOOP
   EXECUTE format('CREATE POLICY bound_worker_scope ON %I AS RESTRICTIVE TO desk_gateway USING
     ((SELECT rolsuper FROM pg_roles WHERE rolname=session_user) OR NOT pg_has_role(session_user,''desk_bound_worker'',''MEMBER'') OR client_id=worker_account())
     WITH CHECK ((SELECT rolsuper FROM pg_roles WHERE rolname=session_user) OR NOT pg_has_role(session_user,''desk_bound_worker'',''MEMBER'') OR client_id=worker_account())',t.tablename);
 END LOOP;
END $$;
CREATE POLICY bound_account_after_fence ON accounts AS RESTRICTIVE FOR SELECT TO desk_gateway USING
 ((SELECT rolsuper FROM pg_roles WHERE rolname=session_user) OR NOT pg_has_role(session_user,'desk_bound_worker','MEMBER')
  OR EXISTS(SELECT FROM mode_settings s WHERE s.client_id=accounts.client_id AND s.v1_fenced IS NOT NULL AND s.ip_checked IS NOT NULL));
COMMIT;
