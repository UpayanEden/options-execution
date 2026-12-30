-- Apply as the migration identity to a dedicated Strategy Desk database.
BEGIN;
SELECT pg_advisory_xact_lock(829004201);
CREATE SCHEMA IF NOT EXISTS desk_v2;
SET LOCAL search_path = desk_v2, pg_catalog;
DO $$ BEGIN
 IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='desk_runtime') THEN CREATE ROLE desk_runtime NOLOGIN; END IF;
 IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='desk_journal') THEN CREATE ROLE desk_journal NOLOGIN; END IF;
END $$;
CREATE TABLE IF NOT EXISTS accounts (
 owner text NOT NULL DEFAULT 'account' CHECK(owner='account'), client_id text PRIMARY KEY,
 credentials bytea NOT NULL, token bytea, valid_until bigint NOT NULL DEFAULT 0,
 generation bigint NOT NULL DEFAULT 0, renewed_by text, renewed_at timestamptz, app_ref text,
 mode text NOT NULL DEFAULT 'paper' CHECK(mode IN ('paper','live')), UNIQUE(owner,client_id)
);
CREATE TABLE IF NOT EXISTS memberships (
 client_id text NOT NULL REFERENCES accounts, subject text NOT NULL,
 role text NOT NULL CHECK(role IN ('full','read')), joined_at timestamptz NOT NULL DEFAULT now(),
 PRIMARY KEY(client_id,subject)
);
CREATE FUNCTION member_role(id text) RETURNS text LANGUAGE sql STABLE SECURITY DEFINER
SET search_path=pg_catalog,desk_v2,pg_temp AS $$
 SELECT role FROM memberships WHERE client_id=id AND subject=current_setting('desk.subject',true)
$$;
CREATE TABLE invitations (
 client_id text NOT NULL REFERENCES accounts, email text NOT NULL, role text NOT NULL CHECK(role IN ('full','read')),
 inviter text NOT NULL, expires timestamptz NOT NULL, accepted_by text, PRIMARY KEY(client_id,email)
);
CREATE TABLE login_attempts (
 proof text PRIMARY KEY, subject text NOT NULL, browser text NOT NULL, client_id text NOT NULL,
 credentials bytea NOT NULL, deadline timestamptz NOT NULL, consumed boolean NOT NULL DEFAULT false,
 published boolean NOT NULL DEFAULT false, generation bigint, renewal boolean NOT NULL
);
CREATE TABLE change_history (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, client_id text NOT NULL, actor text NOT NULL,
 happened_at timestamptz NOT NULL DEFAULT clock_timestamp(), entity text NOT NULL, action text NOT NULL,
 previous jsonb, current_value jsonb
);
CREATE TABLE runner_session_pending(owner text NOT NULL DEFAULT 'account' CHECK(owner='account'), client_id text PRIMARY KEY REFERENCES accounts, UNIQUE(owner,client_id));
CREATE TABLE strategy_stock(owner text NOT NULL CHECK(owner='account'),client text REFERENCES accounts NOT NULL,strategy text,symbol text,enabled integer NOT NULL CHECK(enabled IN (0,1)),params text NOT NULL,version integer NOT NULL,PRIMARY KEY(owner,client,strategy,symbol));
CREATE TABLE strategy_seed(owner text NOT NULL CHECK(owner='account'),client text REFERENCES accounts,PRIMARY KEY(owner,client));
CREATE TABLE strategy_universe_seed(owner text NOT NULL CHECK(owner='account'),client text REFERENCES accounts,strategy text,PRIMARY KEY(owner,client,strategy));
CREATE TABLE desk_fill(owner text NOT NULL CHECK(owner='account'),client text REFERENCES accounts,exchange text,oid text,tid text,instrument text NOT NULL,ts text NOT NULL,qty integer NOT NULL,price text NOT NULL,PRIMARY KEY(owner,client,exchange,oid,tid));
CREATE TABLE desk_assignment(owner text NOT NULL CHECK(owner='account'),client text REFERENCES accounts,oid text,strategy text,position text,underlying text,manual integer,PRIMARY KEY(owner,client,oid));
CREATE TABLE desk_sync(owner text NOT NULL CHECK(owner='account'),client text REFERENCES accounts,updated text,problem text,PRIMARY KEY(owner,client));
CREATE TABLE desk_monitor(owner text NOT NULL CHECK(owner='account'),client text REFERENCES accounts,data text,asof text,problem text,PRIMARY KEY(owner,client));
CREATE TABLE desk_order(owner text NOT NULL CHECK(owner='account'),client text REFERENCES accounts,oid text,day text,stamp text,status text,data text,PRIMARY KEY(owner,client,oid));
CREATE INDEX desk_order_day ON desk_order(client,day);
CREATE TABLE butterfly_paper(id text PRIMARY KEY,owner text NOT NULL CHECK(owner='account'),client text NOT NULL REFERENCES accounts,symbol text NOT NULL,expiry text NOT NULL,body bigint NOT NULL,width bigint NOT NULL,units integer NOT NULL,credit bigint NOT NULL,opened text NOT NULL,closed text,revision integer NOT NULL DEFAULT 0);
CREATE TABLE butterfly_mark(trade text REFERENCES butterfly_paper,revision integer,stamp text NOT NULL,debit bigint NOT NULL,kind text NOT NULL,PRIMARY KEY(trade,revision));
CREATE TABLE migration_batches(source_sha text PRIMARY KEY,completed timestamptz NOT NULL DEFAULT now(),summary jsonb NOT NULL);

CREATE FUNCTION audit_change() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,desk_v2,pg_temp AS $$
DECLARE account_ref text; was jsonb; became jsonb; row_data jsonb;
BEGIN
 was=to_jsonb(OLD); became=to_jsonb(NEW); row_data=coalesce(became,was);
 account_ref=coalesce(row_data->>'client_id',row_data->>'client');
 IF TG_TABLE_NAME='butterfly_mark' THEN SELECT client INTO account_ref FROM butterfly_paper WHERE id=row_data->>'trade'; END IF;
 IF TG_TABLE_NAME='accounts' THEN
   was=was - ARRAY['credentials','token']; became=became - ARRAY['credentials','token'];
 ELSIF TG_TABLE_NAME IN ('desk_order','desk_monitor','desk_sync') THEN
   was=was - ARRAY['data','problem']; became=became - ARRAY['data','problem'];
 END IF;
 INSERT INTO change_history(client_id,actor,entity,action,previous,current_value)
 VALUES(account_ref,coalesce(nullif(current_setting('desk.subject',true),''),'migration'),TG_TABLE_NAME,TG_OP,was,became);
 RETURN NULL;
END $$;
DO $$ DECLARE name text; scope text;
BEGIN
 FOREACH name IN ARRAY ARRAY['accounts','runner_session_pending','strategy_stock','strategy_seed','strategy_universe_seed','desk_fill','desk_assignment','desk_sync','desk_monitor','desk_order','butterfly_paper','butterfly_mark','memberships','invitations','change_history'] LOOP
  scope=CASE WHEN name='butterfly_mark' THEN '(SELECT client FROM butterfly_paper WHERE id=trade)'
             WHEN name IN ('accounts','runner_session_pending','memberships','invitations','change_history') THEN 'client_id' ELSE 'client' END;
  EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY',name);
  EXECUTE format('CREATE POLICY member_read ON %I FOR SELECT TO desk_runtime USING (member_role(%s) IS NOT NULL)',name,scope);
  IF name NOT IN ('change_history','accounts','memberships','invitations') THEN
   EXECUTE format('CREATE POLICY member_write ON %I FOR ALL TO desk_runtime USING (member_role(%s)=''full'') WITH CHECK (member_role(%s)=''full'')',name,scope,scope);
  END IF;
  IF name <> 'change_history' THEN EXECUTE format('CREATE TRIGGER audit_row AFTER INSERT OR UPDATE OR DELETE ON %I FOR EACH ROW EXECUTE FUNCTION audit_change()',name); END IF;
 END LOOP;
END $$;
CREATE POLICY self_invite ON invitations FOR SELECT TO desk_runtime USING (email=current_setting('desk.email',true) AND accepted_by IS NULL AND expires>now());

CREATE FUNCTION invite_member(id text,recipient text,requested text) RETURNS void LANGUAGE plpgsql SECURITY DEFINER
SET search_path=pg_catalog,desk_v2,pg_temp AS $$
BEGIN
 IF member_role(id) IS DISTINCT FROM 'full' THEN RAISE insufficient_privilege; END IF;
 INSERT INTO invitations VALUES(id,lower(recipient),requested,current_setting('desk.subject'),now()+interval '48 hours',NULL)
 ON CONFLICT(client_id,email) DO UPDATE SET role=excluded.role,inviter=excluded.inviter,expires=excluded.expires,accepted_by=NULL;
END $$;
CREATE FUNCTION accept_invitation(id text) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,desk_v2,pg_temp AS $$
DECLARE grant_role text;
BEGIN
 UPDATE invitations SET accepted_by=current_setting('desk.subject') WHERE client_id=id AND email=current_setting('desk.email')
   AND accepted_by IS NULL AND expires>now() RETURNING role INTO grant_role;
 IF NOT FOUND THEN RETURN false; END IF;
 INSERT INTO memberships VALUES(id,current_setting('desk.subject'),grant_role,now()) ON CONFLICT DO NOTHING; RETURN true;
END $$;

-- Only the server invokes publication after checking both returned Kite identities.
CREATE FUNCTION record_login_generation() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,desk_v2,pg_temp AS $$
BEGIN
 IF NOT NEW.renewal THEN SELECT generation INTO NEW.generation FROM accounts WHERE client_id=NEW.client_id; END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER capture_login BEFORE INSERT ON login_attempts FOR EACH ROW EXECUTE FUNCTION record_login_generation();
CREATE FUNCTION login_is_current(key text) RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,desk_v2,pg_temp AS $$
 SELECT EXISTS(SELECT FROM login_attempts a LEFT JOIN accounts c USING(client_id)
 WHERE a.proof=key AND a.subject=current_setting('desk.subject') AND a.browser=current_setting('desk.browser')
 AND a.consumed AND NOT a.published AND a.deadline>now() AND a.generation IS NOT DISTINCT FROM c.generation
 AND (NOT a.renewal OR member_role(a.client_id)='full'))
$$;
CREATE FUNCTION publish_login(key text,new_token bytea,valid bigint,verified_app text) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,desk_v2,pg_temp AS $$
DECLARE a login_attempts; acct accounts;
BEGIN
 UPDATE login_attempts SET published=true WHERE proof=key AND consumed AND NOT published AND deadline>now()
 AND subject=current_setting('desk.subject') AND browser=current_setting('desk.browser') RETURNING * INTO a;
 IF NOT FOUND THEN RETURN false; END IF;
 PERFORM pg_advisory_xact_lock(hashtextextended(a.client_id,17));
 SELECT * INTO acct FROM accounts WHERE client_id=a.client_id FOR UPDATE;
 IF a.generation IS DISTINCT FROM acct.generation OR (a.renewal AND member_role(a.client_id) IS DISTINCT FROM 'full') THEN RETURN false; END IF;
 IF acct.client_id IS NULL THEN
   INSERT INTO accounts(client_id,credentials) VALUES(a.client_id,a.credentials);
 END IF;
 INSERT INTO memberships VALUES(a.client_id,a.subject,'full',now()) ON CONFLICT DO NOTHING;
 -- A proof of identity joins an existing account. Only a separately authorized renewal
 -- replaces its shared credentials or session. Imported accounts have no verified actor.
 IF member_role(a.client_id)='full' AND (a.renewal OR acct.client_id IS NULL OR acct.renewed_by IS NULL OR acct.app_ref=verified_app) THEN
   UPDATE accounts SET credentials=a.credentials,token=new_token,valid_until=valid,generation=generation+1,
      renewed_by=a.subject,renewed_at=now(),app_ref=verified_app WHERE client_id=a.client_id;
 END IF;
 RETURN true;
END $$;
ALTER TABLE login_attempts ENABLE ROW LEVEL SECURITY;
CREATE POLICY own_login ON login_attempts TO desk_runtime USING(subject=current_setting('desk.subject',true) AND browser=current_setting('desk.browser',true))
 WITH CHECK(subject=current_setting('desk.subject',true) AND browser=current_setting('desk.browser',true));
CREATE POLICY session_update ON accounts FOR UPDATE TO desk_runtime USING(member_role(client_id)='full') WITH CHECK(member_role(client_id)='full');

GRANT USAGE ON SCHEMA desk_v2 TO desk_runtime,desk_journal;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA desk_v2 FROM PUBLIC;
GRANT EXECUTE ON FUNCTION member_role(text),invite_member(text,text,text),accept_invitation(text),login_is_current(text),publish_login(text,bytea,bigint,text) TO desk_runtime;
GRANT SELECT ON ALL TABLES IN SCHEMA desk_v2 TO desk_runtime;
REVOKE SELECT ON migration_batches FROM desk_runtime;
GRANT INSERT,UPDATE ON login_attempts TO desk_runtime;
GRANT INSERT,UPDATE ON strategy_stock,strategy_seed,strategy_universe_seed,desk_fill,desk_assignment,desk_sync,desk_order,desk_monitor,butterfly_paper,butterfly_mark,runner_session_pending TO desk_runtime;
GRANT DELETE ON runner_session_pending TO desk_runtime;
GRANT UPDATE(token,valid_until) ON accounts TO desk_runtime;
DO $$ DECLARE name text;
BEGIN
 FOREACH name IN ARRAY ARRAY['accounts','desk_fill','desk_assignment','desk_sync','desk_order','desk_monitor'] LOOP
  EXECUTE format('CREATE POLICY collector ON %I TO desk_journal USING (true) WITH CHECK (true)',name);
 END LOOP;
END $$;
GRANT SELECT ON accounts,desk_fill,desk_assignment,desk_sync,desk_order,desk_monitor TO desk_journal;
GRANT INSERT,UPDATE ON desk_fill,desk_assignment,desk_sync,desk_order,desk_monitor TO desk_journal;
GRANT UPDATE(token,valid_until) ON accounts TO desk_journal;
COMMIT;
