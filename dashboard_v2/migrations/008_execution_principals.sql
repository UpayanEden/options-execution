BEGIN;
SET LOCAL search_path=desk_v2,pg_catalog;
CREATE TABLE execution_principals (
    db_identity name PRIMARY KEY,
    client_id text NOT NULL UNIQUE REFERENCES accounts
);
CREATE FUNCTION execution_session_current(account_id text, observed bigint, key_ref text)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,desk_v2,pg_temp AS $$
    SELECT EXISTS(SELECT FROM accounts a JOIN execution_principals p USING(client_id)
        WHERE p.db_identity=session_user AND a.client_id=account_id AND a.generation=observed
        AND a.app_ref=key_ref AND a.token IS NOT NULL AND a.valid_until>extract(epoch FROM now())
        AND (a.renewed_at AT TIME ZONE 'Asia/Kolkata')::date=(now() AT TIME ZONE 'Asia/Kolkata')::date)
$$;
CREATE FUNCTION reject_execution_session(account_id text, observed bigint)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,desk_v2,pg_temp AS $$
BEGIN
    UPDATE accounts a SET valid_until=0, token=NULL FROM execution_principals p
        WHERE p.db_identity=session_user AND p.client_id=a.client_id AND a.client_id=account_id
        AND a.generation=observed AND a.valid_until>0;
    IF NOT FOUND THEN RETURN false; END IF;
    INSERT INTO mode_settings(client_id,session_rejected) VALUES(account_id,clock_timestamp())
        ON CONFLICT(client_id) DO UPDATE SET session_rejected=excluded.session_rejected,
        matched=NULL,rev=mode_settings.rev+1;
    INSERT INTO member_notifications(client_id,recipient,detail)
        SELECT account_id,subject,'Kite rejected the execution session. Renew and review open positions.'
        FROM memberships WHERE client_id=account_id;
    RETURN true;
END $$;
REVOKE ALL ON FUNCTION execution_session_current(text,bigint,text),reject_execution_session(text,bigint) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION execution_session_current(text,bigint,text),reject_execution_session(text,bigint) TO desk_gateway;
COMMIT;
