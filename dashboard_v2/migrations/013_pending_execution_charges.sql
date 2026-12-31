BEGIN;
SET LOCAL search_path=desk_v2,pg_catalog;
ALTER TABLE executions ALTER COLUMN fee DROP NOT NULL;
ALTER TABLE executions ADD CONSTRAINT known_paper_charge CHECK (mode='live' OR fee IS NOT NULL);
CREATE TABLE confirmed_execution_charges (
 client_id text NOT NULL, mode text NOT NULL CHECK(mode='live'), broker_id text NOT NULL, trade_id text NOT NULL,
 amount numeric NOT NULL CHECK(amount>=0 AND amount<'Infinity'::numeric), evidence_sha256 text NOT NULL CHECK(evidence_sha256 ~ '^[a-f0-9]{64}$'),
 posted timestamptz NOT NULL DEFAULT clock_timestamp(), posted_by name NOT NULL DEFAULT session_user,
 PRIMARY KEY(client_id,mode,broker_id,trade_id), FOREIGN KEY(client_id,mode,broker_id,trade_id)
 REFERENCES executions(client_id,mode,broker_id,trade_id)
);
ALTER TABLE confirmed_execution_charges ENABLE ROW LEVEL SECURITY;
CREATE POLICY member_charge ON confirmed_execution_charges FOR SELECT TO desk_runtime USING(member_role(client_id) IS NOT NULL);
CREATE POLICY gateway_charge ON confirmed_execution_charges FOR SELECT TO desk_gateway USING(
 client_id=current_setting('desk.gateway_account',true) AND
 ((SELECT rolsuper FROM pg_roles WHERE rolname=session_user) OR NOT pg_has_role(session_user,'desk_bound_worker','MEMBER') OR client_id=worker_account()));
GRANT SELECT ON confirmed_execution_charges TO desk_runtime,desk_gateway;
COMMIT;
