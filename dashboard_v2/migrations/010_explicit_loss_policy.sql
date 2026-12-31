BEGIN;
SET LOCAL search_path=desk_v2,pg_catalog;
ALTER TABLE instances ADD COLUMN entry_lots jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(entry_lots)='object');
ALTER TABLE account_limits ALTER COLUMN daily_loss DROP NOT NULL,
    ADD COLUMN daily_loss_disabled boolean NOT NULL DEFAULT false,
    ALTER COLUMN capital DROP NOT NULL,
    ADD COLUMN broker_capital boolean NOT NULL DEFAULT false,
    ADD CONSTRAINT explicit_capital_policy CHECK (broker_capital = (capital IS NULL)),
    ADD CONSTRAINT explicit_daily_loss_policy CHECK (daily_loss_disabled = (daily_loss IS NULL));
CREATE FUNCTION account_preferences(id_arg text, expected bigint, loss numeric, capital_limit numeric,
    max_positions integer, paper_days integer, dual boolean, disable_loss boolean, use_available boolean)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,desk_v2,pg_temp AS $$
BEGIN
    IF member_role(id_arg) IS DISTINCT FROM 'full' THEN RAISE insufficient_privilege; END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('desk-gateway/'||id_arg,29));
    IF disable_loss IS NULL OR dual IS NULL OR disable_loss <> (loss IS NULL)
       OR (loss IS NOT NULL AND (loss<=0 OR loss>= 'Infinity'::numeric))
       OR use_available IS NULL OR use_available <> (capital_limit IS NULL)
       OR (capital_limit IS NOT NULL AND (capital_limit<=0 OR capital_limit >= 'Infinity'::numeric))
       OR max_positions IS NULL OR max_positions NOT BETWEEN 1 AND 10000
       OR paper_days IS NULL OR paper_days NOT BETWEEN 0 AND 365
       OR EXISTS(SELECT FROM accounts WHERE client_id=id_arg AND mode='live') THEN RETURN 'blocked'; END IF;
    INSERT INTO mode_settings(client_id) VALUES(id_arg) ON CONFLICT DO NOTHING;
    IF (SELECT rev FROM mode_settings WHERE client_id=id_arg) IS DISTINCT FROM expected THEN RETURN 'conflict'; END IF;
    INSERT INTO account_limits(client_id,daily_loss,capital,max_open,daily_loss_disabled,broker_capital)
        VALUES(id_arg,loss,capital_limit,max_positions,disable_loss,use_available)
        ON CONFLICT(client_id) DO UPDATE SET daily_loss=excluded.daily_loss,capital=excluded.capital,
            max_open=excluded.max_open,daily_loss_disabled=excluded.daily_loss_disabled,broker_capital=excluded.broker_capital;
    UPDATE mode_settings SET rev=rev+1,min_paper_days=paper_days,two_members=dual,proposal=NULL,first_approver=NULL
        WHERE client_id=id_arg;
    RETURN 'saved';
END $$;
CREATE OR REPLACE FUNCTION account_preferences(id_arg text, expected bigint, loss numeric, capital_limit numeric,
    max_positions integer, paper_days integer, dual boolean)
RETURNS text LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog,desk_v2,pg_temp AS $$
    SELECT account_preferences(id_arg,expected,loss,capital_limit,max_positions,paper_days,dual,false,false)
$$;
REVOKE ALL ON FUNCTION account_preferences(text,bigint,numeric,numeric,integer,integer,boolean,boolean,boolean) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION account_preferences(text,bigint,numeric,numeric,integer,integer,boolean,boolean,boolean) TO desk_runtime;
CREATE OR REPLACE FUNCTION set_mode(id_arg text, target text, expected bigint, selected uuid[]) RETURNS text LANGUAGE plpgsql SECURITY DEFINER
SET search_path=pg_catalog,desk_v2,pg_temp AS $$
DECLARE cfg mode_settings; who text=current_setting('desk.subject',true); ids uuid[]; message text; total integer;
BEGIN
 IF member_role(id_arg) IS DISTINCT FROM 'full' THEN RAISE insufficient_privilege; END IF;
 PERFORM pg_advisory_xact_lock(hashtextextended('desk-gateway/'||id_arg,29));
 INSERT INTO mode_settings(client_id) VALUES(id_arg) ON CONFLICT DO NOTHING;
 SELECT * INTO cfg FROM mode_settings WHERE client_id=id_arg FOR UPDATE;
 IF cfg.rev<>expected THEN RETURN 'conflict'; END IF;
 IF target='live' THEN
   SELECT array_agg(DISTINCT k ORDER BY k) INTO ids FROM unnest(selected) k;
   IF ids IS NULL OR cfg.ip_checked IS NULL OR cfg.v1_fenced IS NULL OR
      cfg.matched IS NULL OR cfg.matched<now()-interval '1 minute' OR
      NOT EXISTS(SELECT FROM accounts WHERE client_id=id_arg AND token IS NOT NULL AND valid_until>extract(epoch FROM now())
          AND renewed_at IS NOT NULL AND (renewed_at AT TIME ZONE 'Asia/Kolkata')::date=(now() AT TIME ZONE 'Asia/Kolkata')::date
          AND (cfg.session_rejected IS NULL OR cfg.session_rejected<renewed_at)) OR
      NOT EXISTS(SELECT FROM account_limits WHERE client_id=id_arg AND (daily_loss>0 OR daily_loss_disabled)) OR
      EXISTS(SELECT FROM recon_blocks WHERE client_id=id_arg AND mode='live') THEN RETURN 'blocked'; END IF;
   SELECT count(*) INTO total FROM instances i WHERE i.client_id=id_arg AND i.id=ANY(ids) AND i.enabled AND i.strategy='iron_condor' AND
      (SELECT count(DISTINCT (e.at_time AT TIME ZONE 'Asia/Kolkata')::date) FROM executions e
       JOIN trade_positions p ON e.position_id=p.id WHERE p.instance_id=i.id AND e.mode='paper')>=cfg.min_paper_days;
   IF total<>cardinality(ids) THEN RETURN 'blocked'; END IF;
   IF cfg.two_members AND (cfg.proposal IS DISTINCT FROM to_jsonb(ids) OR cfg.first_approver IS NULL) THEN
      UPDATE mode_settings SET rev=rev+1,proposal=to_jsonb(ids),first_approver=who WHERE client_id=id_arg;
      RETURN 'pending';
   END IF;
   IF cfg.two_members AND cfg.first_approver=who THEN RETURN 'blocked'; END IF;
   UPDATE instances SET approved_live=(id=ANY(ids)) WHERE client_id=id_arg;
 ELSIF target='paper' THEN
   UPDATE instances SET approved_live=false WHERE client_id=id_arg;
 ELSE RETURN 'blocked'; END IF;
 UPDATE accounts SET mode=target WHERE client_id=id_arg;
 UPDATE mode_settings SET rev=rev+1,first_approver=NULL,proposal=NULL WHERE client_id=id_arg;
 message='New trades set to '||target;
 INSERT INTO mode_events(client_id,actor,detail) VALUES(id_arg,who,message);
 INSERT INTO member_notifications(client_id,recipient,detail)
 SELECT id_arg,subject,message FROM memberships WHERE client_id=id_arg AND subject<>who;
 RETURN 'saved';
END $$;
COMMIT;
