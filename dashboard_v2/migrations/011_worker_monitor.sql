BEGIN;
SET LOCAL search_path=desk_v2,pg_catalog;
DO $$ BEGIN
 IF NOT EXISTS(SELECT FROM pg_roles WHERE rolname='desk_worker_monitor') THEN
    CREATE ROLE desk_worker_monitor NOLOGIN;
 END IF;
END $$;
CREATE TABLE worker_monitors(db_identity name PRIMARY KEY,client_id text NOT NULL UNIQUE REFERENCES accounts);
CREATE FUNCTION worker_standby() RETURNS TABLE(mode text,instances bigint,enabled bigint,open_positions bigint)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,desk_v2,pg_temp AS $$
 SELECT a.mode,(SELECT count(*) FROM instances i WHERE i.client_id=a.client_id),
   (SELECT count(*) FROM instances i WHERE i.client_id=a.client_id AND i.enabled),
   (SELECT count(*) FROM trade_positions p WHERE p.client_id=a.client_id AND p.state<>'CLOSED')
 FROM worker_monitors m JOIN accounts a USING(client_id) WHERE m.db_identity=session_user
$$;
REVOKE ALL ON FUNCTION worker_standby() FROM PUBLIC;
GRANT USAGE ON SCHEMA desk_v2 TO desk_worker_monitor;
GRANT EXECUTE ON FUNCTION worker_standby() TO desk_worker_monitor;
COMMIT;
