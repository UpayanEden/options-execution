BEGIN;
SET LOCAL search_path=desk_v2,pg_catalog;
CREATE TABLE mode_settings(
 client_id text PRIMARY KEY REFERENCES accounts,
 rev bigint NOT NULL DEFAULT 0,min_paper_days integer NOT NULL DEFAULT 10 CHECK(min_paper_days>=1),
 two_members boolean NOT NULL DEFAULT false,first_approver text, proposal jsonb,
 ip_checked timestamptz,v1_fenced timestamptz,matched timestamptz,session_rejected timestamptz
);
CREATE TABLE mode_events(id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,client_id text NOT NULL REFERENCES accounts,
 actor text NOT NULL,at_time timestamptz NOT NULL DEFAULT now(), detail text NOT NULL);
CREATE TABLE member_notifications(id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,client_id text NOT NULL REFERENCES accounts,
 recipient text NOT NULL,at_time timestamptz NOT NULL DEFAULT now(),detail text NOT NULL);
DO $$ DECLARE n text; BEGIN
 FOREACH n IN ARRAY ARRAY['mode_settings','mode_events','member_notifications'] LOOP
 EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY',n);
 EXECUTE format('CREATE POLICY console_member ON %I FOR SELECT TO desk_runtime USING(member_role(client_id) IS NOT NULL)',n);
 EXECUTE format('CREATE POLICY console_engine ON %I FOR SELECT TO desk_gateway USING(client_id=current_setting(''desk.gateway_account'',true))',n);
 EXECUTE format('GRANT SELECT ON %I TO desk_runtime,desk_gateway',n);
 END LOOP;
END $$;
-- The service can record verified evidence independently. A member cannot self-attest a fence or reconciliation.
CREATE FUNCTION set_mode(id_arg text, target text, expected bigint, selected uuid[]) RETURNS text LANGUAGE plpgsql SECURITY DEFINER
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
      NOT EXISTS(SELECT FROM account_limits WHERE client_id=id_arg AND daily_loss>0) OR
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
CREATE FUNCTION edit_instance(id_arg text,instance_arg uuid,action text,expected bigint,stock_list text[], parameters jsonb)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,desk_v2,pg_temp AS $$
DECLARE v instances; opens boolean;
BEGIN
 IF member_role(id_arg) IS DISTINCT FROM 'full' THEN RAISE insufficient_privilege; END IF;
 PERFORM pg_advisory_xact_lock(hashtextextended('desk-gateway/'||id_arg,29));
 IF action='create' THEN
   INSERT INTO instances(id,client_id,strategy,symbols,settings) VALUES(instance_arg,id_arg,'iron_condor',stock_list,parameters);
   RETURN 'saved';
 END IF;
 SELECT * INTO v FROM instances WHERE id=instance_arg AND client_id=id_arg FOR UPDATE;
 IF v.id IS NULL THEN RETURN 'missing'; END IF;
 IF expected<>v.revision OR expected IS NULL THEN RETURN 'conflict'; END IF;
 IF action='save' THEN
   IF v.lab_run IS NOT NULL OR v.enabled OR EXISTS(SELECT FROM trade_positions WHERE instance_id=v.id AND state<>'CLOSED') THEN RETURN 'blocked'; END IF;
   UPDATE instances SET settings=parameters,symbols=stock_list,revision=revision+1,approved_live=false WHERE id=v.id;
 ELSIF action IN ('start','stop') THEN
   IF action='start' AND (cardinality(v.symbols)=0 OR v.strategy<>'iron_condor') THEN RETURN 'blocked'; END IF;
   UPDATE instances SET enabled=(action='start'),revision=revision+1 WHERE id=v.id;
   SELECT EXISTS(SELECT FROM trade_positions WHERE instance_id=v.id AND state<>'CLOSED') INTO opens;
   INSERT INTO runner_state(client_id,instance_id,allow_entries,health) VALUES(id_arg,v.id,action='start',
     CASE WHEN action='start' THEN 'STARTING' WHEN opens THEN 'MANAGING' ELSE 'STOPPED' END)
   ON CONFLICT(client_id,instance_id) DO UPDATE SET allow_entries=excluded.allow_entries,health=excluded.health;
 ELSE RETURN 'blocked'; END IF;
 RETURN 'saved';
END $$;
CREATE FUNCTION account_preferences(id_arg text, expected bigint, loss numeric, capital_limit numeric,
 max_positions integer, paper_days integer, dual boolean) RETURNS text LANGUAGE plpgsql SECURITY DEFINER
SET search_path=pg_catalog,desk_v2,pg_temp AS $$
BEGIN
 IF member_role(id_arg) IS DISTINCT FROM 'full' THEN RAISE insufficient_privilege; END IF;
 PERFORM pg_advisory_xact_lock(hashtextextended('desk-gateway/'||id_arg,29));
 INSERT INTO mode_settings(client_id) VALUES(id_arg) ON CONFLICT DO NOTHING;
 IF (SELECT rev FROM mode_settings WHERE client_id=id_arg)<>expected THEN RETURN 'conflict'; END IF;
 IF NOT (loss>0 AND capital_limit>0 AND max_positions BETWEEN 1 AND 10000 AND paper_days BETWEEN 1 AND 365)
    OR EXISTS(SELECT FROM accounts WHERE client_id=id_arg AND mode='live') THEN RETURN 'blocked'; END IF;
 INSERT INTO account_limits VALUES(id_arg,loss,capital_limit,max_positions)
 ON CONFLICT(client_id) DO UPDATE SET daily_loss=excluded.daily_loss,capital=excluded.capital,max_open=excluded.max_open;
 UPDATE mode_settings SET rev=rev+1,min_paper_days=paper_days,two_members=dual,proposal=NULL,first_approver=NULL WHERE client_id=id_arg;
 RETURN 'saved';
END $$;
REVOKE ALL ON FUNCTION account_preferences(text,bigint,numeric,numeric,integer,integer,boolean) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION account_preferences(text,bigint,numeric,numeric,integer,integer,boolean) TO desk_runtime;
CREATE TRIGGER limit_edit AFTER INSERT OR UPDATE ON account_limits FOR EACH ROW EXECUTE FUNCTION audit_change();
CREATE TRIGGER preference_edit AFTER INSERT OR UPDATE ON mode_settings FOR EACH ROW EXECUTE FUNCTION audit_change();
CREATE TRIGGER instance_edit AFTER INSERT OR UPDATE ON instances FOR EACH ROW EXECUTE FUNCTION audit_change();
REVOKE ALL ON FUNCTION set_mode(text,text,bigint,uuid[]),edit_instance(text,uuid,text,bigint,text[],jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION set_mode(text,text,bigint,uuid[]),edit_instance(text,uuid,text,bigint,text[],jsonb) TO desk_runtime;
COMMIT;
