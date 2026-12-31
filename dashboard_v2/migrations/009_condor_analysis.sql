BEGIN;
SET LOCAL search_path = desk_v2, pg_catalog;

CREATE TABLE condor_candidates (
    client_id text NOT NULL REFERENCES accounts,
    ordinal integer NOT NULL CHECK (ordinal > 0),
    symbol text NOT NULL CHECK (symbol ~ '^[A-Z0-9][A-Z0-9&-]{0,39}$'),
    stock_name text NOT NULL,
    priority integer NOT NULL CHECK (priority > 0),
    lots integer NOT NULL CHECK (lots > 0),
    lot_month date NOT NULL,
    original_distance numeric NOT NULL CHECK (original_distance BETWEEN 0 AND 100),
    original_switch_pct numeric CHECK (original_switch_pct BETWEEN 0 AND 100),
    original_premium_pct numeric CHECK (original_premium_pct BETWEEN 0 AND 100),
    put_distance numeric NOT NULL CHECK (put_distance > 0 AND put_distance < 100),
    call_distance numeric NOT NULL CHECK (call_distance > 0 AND call_distance < 100),
    switch_pct numeric NOT NULL CHECK (switch_pct BETWEEN 0 AND 100),
    premium_floor_pct numeric NOT NULL CHECK (premium_floor_pct BETWEEN 0 AND 100),
    PRIMARY KEY (client_id, symbol),
    UNIQUE (client_id, ordinal)
);
ALTER TABLE condor_candidates ENABLE ROW LEVEL SECURITY;
CREATE POLICY member_read ON condor_candidates FOR SELECT TO desk_runtime
    USING (member_role(client_id) IS NOT NULL);
GRANT SELECT ON condor_candidates TO desk_runtime;
CREATE TRIGGER audit_row AFTER INSERT OR UPDATE OR DELETE ON condor_candidates
    FOR EACH ROW EXECUTE FUNCTION audit_change();
COMMIT;
