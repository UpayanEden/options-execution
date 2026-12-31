BEGIN;
SET LOCAL search_path=desk_v2,pg_catalog;
ALTER TABLE mode_settings DROP CONSTRAINT mode_settings_min_paper_days_check,
    ADD CONSTRAINT mode_settings_min_paper_days_check CHECK (min_paper_days BETWEEN 0 AND 365);
CREATE OR REPLACE FUNCTION account_preferences(id_arg text, expected bigint, loss numeric, capital_limit numeric,
 max_positions integer, paper_days integer, dual boolean) RETURNS text LANGUAGE plpgsql SECURITY DEFINER
SET search_path=pg_catalog,desk_v2,pg_temp AS $$
BEGIN
 IF member_role(id_arg) IS DISTINCT FROM 'full' THEN RAISE insufficient_privilege; END IF;
 PERFORM pg_advisory_xact_lock(hashtextextended('desk-gateway/'||id_arg,29));
 INSERT INTO mode_settings(client_id) VALUES(id_arg) ON CONFLICT DO NOTHING;
 IF (SELECT rev FROM mode_settings WHERE client_id=id_arg)<>expected THEN RETURN 'conflict'; END IF;
 IF NOT (loss>0 AND capital_limit>0 AND max_positions BETWEEN 1 AND 10000 AND paper_days BETWEEN 0 AND 365)
    OR EXISTS(SELECT FROM accounts WHERE client_id=id_arg AND mode='live') THEN RETURN 'blocked'; END IF;
 INSERT INTO account_limits VALUES(id_arg,loss,capital_limit,max_positions)
 ON CONFLICT(client_id) DO UPDATE SET daily_loss=excluded.daily_loss,capital=excluded.capital,max_open=excluded.max_open;
 UPDATE mode_settings SET rev=rev+1,min_paper_days=paper_days,two_members=dual,proposal=NULL,first_approver=NULL WHERE client_id=id_arg;
 RETURN 'saved';
END $$;
COMMIT;
