BEGIN;
SELECT pg_advisory_xact_lock(829004201);
SET LOCAL search_path=desk_v2,pg_catalog;
DO $$ BEGIN IF NOT EXISTS(SELECT FROM pg_roles WHERE rolname='desk_gateway') THEN CREATE ROLE desk_gateway NOLOGIN; END IF; END $$;
CREATE TABLE account_limits(client_id text PRIMARY KEY REFERENCES accounts, daily_loss numeric NOT NULL CHECK(daily_loss>0),capital numeric NOT NULL CHECK(capital>0),max_open integer NOT NULL CHECK(max_open>0));
CREATE TABLE instances(id uuid PRIMARY KEY,client_id text NOT NULL REFERENCES accounts,strategy text NOT NULL,approved_live boolean NOT NULL DEFAULT false,revision bigint NOT NULL DEFAULT 1,UNIQUE(client_id,id));
CREATE TABLE trade_positions(id uuid PRIMARY KEY,client_id text NOT NULL,instance_id uuid NOT NULL,symbol text NOT NULL,mode text NOT NULL CHECK(mode IN ('paper','live')),state text NOT NULL,
 margin numeric NOT NULL DEFAULT 0 CHECK(margin>=0),rev bigint NOT NULL DEFAULT 0,reviewed_rev bigint,opened timestamptz NOT NULL,UNIQUE(client_id,id),FOREIGN KEY(client_id,instance_id) REFERENCES instances(client_id,id));
CREATE TABLE order_groups(id uuid PRIMARY KEY,client_id text NOT NULL,position_id uuid NOT NULL,instance_id uuid NOT NULL,request_key text NOT NULL,payload jsonb NOT NULL,operation text NOT NULL CHECK(operation IN ('enter','adjust','exit')),state text NOT NULL,created timestamptz NOT NULL,priority integer NOT NULL,
 UNIQUE(client_id,instance_id,request_key),UNIQUE(client_id,id),FOREIGN KEY(client_id,position_id) REFERENCES trade_positions(client_id,id),FOREIGN KEY(client_id,instance_id) REFERENCES instances(client_id,id));
CREATE TABLE order_steps(client_id text NOT NULL,group_id uuid NOT NULL,seq integer NOT NULL,tag varchar(20) NOT NULL CHECK(tag ~ '^[A-Za-z0-9]{1,20}$'),spec jsonb NOT NULL,
 state text NOT NULL DEFAULT 'READY',broker_id text,PRIMARY KEY(client_id,group_id,seq),UNIQUE(client_id,tag),FOREIGN KEY(client_id,group_id) REFERENCES order_groups(client_id,id));
CREATE TABLE executions(client_id text NOT NULL,mode text NOT NULL,broker_id text NOT NULL,trade_id text NOT NULL,tag varchar(20) NOT NULL,position_id uuid NOT NULL,contract text NOT NULL,units bigint NOT NULL CHECK(units<>0),price numeric NOT NULL CHECK(price>0),fee numeric NOT NULL CHECK(fee>=0),realized numeric NOT NULL,at_time timestamptz NOT NULL,
 PRIMARY KEY(client_id,mode,broker_id,trade_id),FOREIGN KEY(client_id,position_id) REFERENCES trade_positions(client_id,id),FOREIGN KEY(client_id,tag) REFERENCES order_steps(client_id,tag));
CREATE TABLE inventory(client_id text NOT NULL,position_id uuid NOT NULL,contract text NOT NULL,spec jsonb NOT NULL,units bigint NOT NULL,basis numeric NOT NULL,PRIMARY KEY(client_id,position_id,contract),FOREIGN KEY(client_id,position_id) REFERENCES trade_positions(client_id,id));
CREATE TABLE recon_blocks(client_id text NOT NULL REFERENCES accounts,symbol text NOT NULL,mode text NOT NULL,opened timestamptz NOT NULL,detail text NOT NULL,PRIMARY KEY(client_id,symbol,mode));
CREATE TABLE gateway_events(id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,client_id text NOT NULL REFERENCES accounts,position_id uuid,at_time timestamptz NOT NULL,kind text NOT NULL,detail text NOT NULL);
CREATE TABLE request_budget(client_id text NOT NULL REFERENCES accounts,bucket text NOT NULL,at_time timestamptz NOT NULL);
CREATE INDEX budget_lookup ON request_budget(client_id,bucket,at_time);
CREATE INDEX open_positions ON trade_positions(client_id,mode,state);
CREATE INDEX pending_groups ON order_groups(client_id,state,priority,created);
GRANT USAGE ON SCHEMA desk_v2 TO desk_gateway;
GRANT SELECT ON accounts TO desk_gateway;
GRANT USAGE,SELECT ON SEQUENCE gateway_events_id_seq TO desk_gateway;
CREATE POLICY gateway_account ON accounts FOR SELECT TO desk_gateway USING(client_id=current_setting('desk.gateway_account',true));
DO $$ DECLARE name text;
BEGIN
 FOREACH name IN ARRAY ARRAY['account_limits','instances','trade_positions','order_groups','order_steps','executions','inventory','recon_blocks','gateway_events','request_budget'] LOOP
  EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY',name);
  EXECUTE format('CREATE POLICY member_read ON %I FOR SELECT TO desk_runtime USING(member_role(client_id) IS NOT NULL)',name);
  EXECUTE format('CREATE POLICY gateway_scope ON %I TO desk_gateway USING(client_id=current_setting(''desk.gateway_account'',true)) WITH CHECK(client_id=current_setting(''desk.gateway_account'',true))',name);
  EXECUTE format('GRANT SELECT ON %I TO desk_runtime,desk_gateway',name);
 END LOOP;
END $$;
GRANT INSERT,UPDATE ON trade_positions,order_groups,order_steps,inventory,recon_blocks TO desk_gateway;
GRANT INSERT ON executions,gateway_events,request_budget TO desk_gateway;
COMMIT;
