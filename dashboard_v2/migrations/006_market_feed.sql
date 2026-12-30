BEGIN;
SET LOCAL search_path=desk_v2,pg_catalog;
DO $$ BEGIN IF NOT EXISTS(SELECT FROM pg_roles WHERE rolname='desk_feed') THEN CREATE ROLE desk_feed NOLOGIN; END IF; END $$;
CREATE TABLE feed_principals(db_identity name PRIMARY KEY,client_id text NOT NULL UNIQUE REFERENCES accounts);
CREATE FUNCTION feed_session() RETURNS TABLE(client_id text,generation bigint,credentials bytea,token bytea)
LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog,desk_v2,pg_temp AS $$
 SELECT a.client_id,a.generation,a.credentials,a.token FROM accounts a JOIN feed_principals f USING(client_id)
 WHERE f.db_identity=session_user AND a.token IS NOT NULL AND a.valid_until>extract(epoch FROM now())
$$;
CREATE FUNCTION reject_feed_session(observed bigint) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER
SET search_path=pg_catalog,desk_v2,pg_temp AS $$
DECLARE target text;
BEGIN
 UPDATE accounts a SET valid_until=0,token=NULL FROM feed_principals f WHERE f.db_identity=session_user
 AND f.client_id=a.client_id AND a.generation=observed AND a.valid_until>0 RETURNING a.client_id INTO target;
 IF target IS NULL THEN RETURN false; END IF;
 INSERT INTO mode_settings(client_id,session_rejected) VALUES(target,now()) ON CONFLICT(client_id)
 DO UPDATE SET session_rejected=now(),matched=NULL,rev=mode_settings.rev+1;
 INSERT INTO member_notifications(client_id,recipient,detail) SELECT target,subject,
 'Kite rejected the shared session. Renew now. New entries are paused; check open positions.'
 FROM memberships WHERE client_id=target;
 RETURN true;
END $$;
REVOKE ALL ON FUNCTION feed_session(),reject_feed_session(bigint) FROM PUBLIC;
GRANT USAGE ON SCHEMA desk_v2 TO desk_feed;
GRANT EXECUTE ON FUNCTION feed_session(),reject_feed_session(bigint) TO desk_feed;
CREATE FUNCTION feed_session_invalid() RETURNS boolean LANGUAGE sql SECURITY DEFINER
SET search_path=pg_catalog,desk_v2,pg_temp AS $$
 SELECT EXISTS(SELECT FROM accounts a JOIN feed_principals f USING(client_id)
   WHERE a.client_id=current_setting('desk.gateway_account',true) AND
   (a.token IS NULL OR a.valid_until<=extract(epoch FROM now())))
$$;
REVOKE ALL ON FUNCTION feed_session_invalid() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION feed_session_invalid() TO desk_gateway;
COMMIT;
