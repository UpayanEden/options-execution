"""Server-side live prerequisites shared by order creation and leg dispatch."""
from .store import one


def ready(db,client,instance,entering,group=None):
    facts=one(db,"""SELECT a.mode, i.approved_live, i.enabled, cfg.min_paper_days,
        a.token IS NOT NULL AND a.valid_until>extract(epoch FROM now())
          AND (a.renewed_at AT TIME ZONE 'Asia/Kolkata')::date=(now() AT TIME ZONE 'Asia/Kolkata')::date
          AND (cfg.session_rejected IS NULL OR a.renewed_at>cfg.session_rejected) AS session_ok,
        cfg.ip_checked IS NOT NULL AND cfg.v1_fenced IS NOT NULL AS exclusive,
        cfg.matched BETWEEN clock_timestamp()-interval '1 minute' AND clock_timestamp() AS matched,
        EXISTS(SELECT FROM account_limits l WHERE l.client_id=a.client_id AND (l.daily_loss>0 OR l.daily_loss_disabled)) AS limited,
        NOT EXISTS(SELECT FROM recon_blocks b WHERE b.client_id=a.client_id AND b.mode='live') AS clear,
        NOT EXISTS(SELECT FROM entry_retries r JOIN order_groups g ON g.id=r.group_id
            WHERE r.client_id=a.client_id AND r.state='RELEASED' AND g.state='ACTIVE'
              AND r.group_id IS DISTINCT FROM %s::uuid) AS retry_clear,
        (SELECT count(DISTINCT (e.at_time AT TIME ZONE 'Asia/Kolkata')::date)
         FROM executions e JOIN trade_positions p ON p.id=e.position_id WHERE p.instance_id=i.id AND e.mode='paper') AS days
        FROM accounts a JOIN instances i ON i.client_id=a.client_id JOIN mode_settings cfg ON cfg.client_id=a.client_id
        WHERE a.client_id=%s AND i.id=%s""",(group,client,instance))
    if not facts or not facts["exclusive"] or not facts["session_ok"]:
        return False
    if not entering:
        return True
    return (facts["mode"]=="live" and facts["approved_live"] and facts["enabled"] and facts["matched"]
            and facts["retry_clear"] and facts["limited"] and facts["clear"] and facts["days"]>=facts["min_paper_days"])
