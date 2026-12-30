BEGIN;
SET LOCAL search_path=desk_v2,pg_catalog;
CREATE TABLE lab_runs (
 id uuid PRIMARY KEY,client_id text NOT NULL REFERENCES accounts, strategy text NOT NULL,
 settings jsonb NOT NULL, symbols text[] NOT NULL, start_day date NOT NULL, end_day date NOT NULL,
 unseen_from date NOT NULL, dataset text NOT NULL, data_version text NOT NULL, code_version text NOT NULL,
 slip_ticks integer NOT NULL CHECK(slip_ticks BETWEEN 0 AND 100), created timestamptz NOT NULL DEFAULT now(),
 risk jsonb NOT NULL, status text NOT NULL DEFAULT 'QUEUED' CHECK(status IN ('QUEUED','RUNNING','DONE','INCOMPLETE','FAILED')),
 result jsonb, UNIQUE(client_id,id),CHECK(start_day<unseen_from AND unseen_from<=end_day)
);
ALTER TABLE instances ADD COLUMN lab_run uuid;
ALTER TABLE instances ADD FOREIGN KEY(client_id,lab_run) REFERENCES lab_runs(client_id,id);
CREATE UNIQUE INDEX one_lab_deployment ON instances(client_id,lab_run) WHERE lab_run IS NOT NULL;
ALTER TABLE lab_runs ENABLE ROW LEVEL SECURITY;
CREATE POLICY lab_members ON lab_runs FOR SELECT TO desk_runtime USING(member_role(client_id) IS NOT NULL);
CREATE POLICY lab_submit ON lab_runs FOR INSERT TO desk_runtime WITH CHECK(member_role(client_id)='full' AND status='QUEUED' AND result IS NULL);
CREATE POLICY lab_worker ON lab_runs TO desk_gateway USING(client_id=current_setting('desk.gateway_account',true))
 WITH CHECK(client_id=current_setting('desk.gateway_account',true));
GRANT SELECT ON lab_runs TO desk_runtime,desk_gateway;
GRANT INSERT(id,client_id,strategy,settings,symbols,start_day,end_day,unseen_from,dataset,data_version,code_version,slip_ticks) ON lab_runs TO desk_runtime;
GRANT UPDATE(status,result) ON lab_runs TO desk_gateway;
CREATE FUNCTION pin_lab_risk() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path=pg_catalog,desk_v2,pg_temp AS $$
BEGIN
 SELECT to_jsonb(l)-'client_id' INTO NEW.risk FROM account_limits l WHERE l.client_id=NEW.client_id;
 IF NEW.risk IS NULL THEN RAISE EXCEPTION 'Set account limits before submitting a run'; END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER lab_risk BEFORE INSERT ON lab_runs FOR EACH ROW EXECUTE FUNCTION pin_lab_risk();
CREATE TRIGGER lab_submission AFTER INSERT ON lab_runs FOR EACH ROW EXECUTE FUNCTION audit_change();
CREATE FUNCTION deploy_lab(id_arg uuid,instance_arg uuid) RETURNS uuid LANGUAGE plpgsql SECURITY DEFINER
SET search_path=pg_catalog,desk_v2,pg_temp AS $$
DECLARE r lab_runs; existing uuid;
BEGIN
 SELECT * INTO r FROM lab_runs WHERE id=id_arg;
 IF r.id IS NULL OR member_role(r.client_id) IS DISTINCT FROM 'full' THEN RAISE insufficient_privilege; END IF;
 IF r.status<>'DONE' OR r.strategy<>'iron_condor' THEN RAISE EXCEPTION 'Run is unavailable'; END IF;
 INSERT INTO instances(id,client_id,strategy,settings,symbols,lab_run,approved_live,enabled)
 VALUES(instance_arg,r.client_id,r.strategy,r.settings,r.symbols,r.id,false,false)
 ON CONFLICT DO NOTHING;
 SELECT id INTO existing FROM instances WHERE client_id=r.client_id AND lab_run=r.id;
 IF existing IS NULL THEN RAISE EXCEPTION 'Deployment conflict'; END IF;
 RETURN existing;
END $$;
REVOKE ALL ON FUNCTION deploy_lab(uuid,uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION deploy_lab(uuid,uuid) TO desk_runtime;
COMMIT;
