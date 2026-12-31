BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL search_path=desk_v2,pg_catalog;
SELECT CASE WHEN (SELECT count(*) FROM accounts)=1 AND count(*)=1 AND bool_and(
  a.mode='paper' AND a.valid_until>extract(epoch FROM now()) AND a.token IS NOT NULL
  AND (a.renewed_at AT TIME ZONE 'Asia/Kolkata')::date=(now() AT TIME ZONE 'Asia/Kolkata')::date
  AND m.problem='' AND s.problem='' AND m.asof::timestamptz BETWEEN now()-interval '3 minutes' AND now()
  AND s.updated::timestamptz BETWEEN now()-interval '3 minutes' AND now()
  AND m.asof::timestamptz>a.renewed_at AND s.updated::timestamptz>a.renewed_at
  AND jsonb_typeof(m.data::jsonb->'positions')='array'
  AND NOT EXISTS(SELECT FROM jsonb_array_elements(m.data::jsonb->'positions') p
    WHERE (p->>'quantity')::int IS DISTINCT FROM 0)
  AND NOT EXISTS(SELECT FROM desk_order o WHERE o.client=a.client_id
    AND o.day=(now() AT TIME ZONE 'Asia/Kolkata')::date::text AND coalesce(o.status,'') NOT IN ('COMPLETE','CANCELLED','REJECTED'))
  AND NOT EXISTS(SELECT FROM trade_positions p WHERE p.client_id=a.client_id AND p.state<>'CLOSED')
  AND NOT EXISTS(SELECT FROM order_groups g WHERE g.client_id=a.client_id AND g.state='ACTIVE'))
  THEN 'FLAT_AND_CURRENT' ELSE 'BLOCKED' END
FROM accounts a JOIN desk_monitor m ON m.client=a.client_id JOIN desk_sync s ON s.client=a.client_id;
COMMIT;
