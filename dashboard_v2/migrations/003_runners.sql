BEGIN;
SET LOCAL search_path=desk_v2,pg_catalog;
CREATE TABLE runner_state (
    client_id text NOT NULL, instance_id uuid NOT NULL, epoch bigint NOT NULL DEFAULT 0,
    holder uuid, expires timestamptz, heartbeat timestamptz, reconciled boolean NOT NULL DEFAULT false,
    allow_entries boolean NOT NULL DEFAULT true, health text NOT NULL DEFAULT 'STOPPED',
    PRIMARY KEY(client_id,instance_id), FOREIGN KEY(client_id,instance_id) REFERENCES instances(client_id,id)
);
ALTER TABLE runner_state ENABLE ROW LEVEL SECURITY;
CREATE POLICY runner_member_read ON runner_state FOR SELECT TO desk_runtime USING(member_role(client_id) IS NOT NULL);
CREATE POLICY runner_engine ON runner_state TO desk_gateway
USING(client_id=current_setting('desk.gateway_account',true)) WITH CHECK(client_id=current_setting('desk.gateway_account',true));
GRANT SELECT ON runner_state TO desk_runtime;
GRANT SELECT,INSERT,UPDATE ON runner_state TO desk_gateway;
ALTER TABLE instances ADD COLUMN settings jsonb NOT NULL DEFAULT '{}';
ALTER TABLE instances ADD COLUMN symbols text[] NOT NULL DEFAULT '{}';
ALTER TABLE instances ADD COLUMN enabled boolean NOT NULL DEFAULT false;
CREATE TABLE runner_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, client_id text NOT NULL,instance_id uuid NOT NULL,
    at_time timestamptz NOT NULL DEFAULT clock_timestamp(), kind text NOT NULL, detail text NOT NULL,
    FOREIGN KEY(client_id,instance_id) REFERENCES instances(client_id,id)
);
ALTER TABLE runner_events ENABLE ROW LEVEL SECURITY;
CREATE POLICY events_member_read ON runner_events FOR SELECT TO desk_runtime USING(member_role(client_id) IS NOT NULL);
CREATE POLICY events_service ON runner_events TO desk_gateway USING(client_id=current_setting('desk.gateway_account',true))
WITH CHECK(client_id=current_setting('desk.gateway_account',true));
GRANT SELECT ON runner_events TO desk_runtime,desk_gateway;
GRANT INSERT ON runner_events TO desk_gateway;
GRANT USAGE ON SEQUENCE runner_events_id_seq TO desk_gateway;
COMMIT;
