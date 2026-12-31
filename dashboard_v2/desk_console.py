"""Account console for PostgreSQL-backed Strategy Desk."""
import csv
import io
import json
import os
import re
from datetime import date,datetime,timezone
from decimal import Decimal
from pathlib import Path
from uuid import UUID,uuid4
from zoneinfo import ZoneInfo

from flask import Response,Blueprint,abort,flash,g,redirect,render_template,request,session,url_for
from pgstore import authorize,transaction

console=Blueprint("console",__name__)
IST=ZoneInfo("Asia/Kolkata")
PAGES={"desk":"Desk","positions":"Positions and margins","orders":"Orders","reports":"Reports",
       "runners":"Strategy runners","iron-condor":"Iron Condor","cash-momentum":"Cash Momentum",
       "butterfly":"Iron Butterfly","lab":"Strategy lab","runs":"Saved backtests","go-live":"Review live trading"}
NAMES={"condor":"Iron Condor","momentum":"Cash Momentum","butterfly":"Iron Butterfly"}
MAP={"condor":"iron_condor","momentum":"cash_momentum","butterfly":"iron_butterfly"}


def stamp(value):
    return value.astimezone(IST).strftime("%d %b %Y, %H:%M:%S IST") if value else "Unavailable"


def rupees(value):
    if value is None:
        return "Unavailable"
    sign="−" if value<0 else ""
    whole,frac=f"{abs(Decimal(value)):.2f}".split(".")
    prefix=whole[:-3]
    groups=[]
    while prefix:
        groups.insert(0,prefix[-2:])
        prefix=prefix[:-2]
    return sign+"₹"+",".join(groups+[whole[-3:]])+"."+frac


def checks(db,client,cfg):
    from engine_v2.settings import server_settings
    row=db.execute("""SELECT token IS NOT NULL AND valid_until>extract(epoch FROM now())
           AND (renewed_at AT TIME ZONE 'Asia/Kolkata')::date=(now() AT TIME ZONE 'Asia/Kolkata')::date
           AND (?::timestamptz IS NULL OR renewed_at>?) FROM accounts WHERE client_id=?""",
           (cfg.get("session_rejected"),cfg.get("session_rejected"),client)).fetchone()
    now=datetime.now(timezone.utc)
    matched=cfg.get("matched")
    return [
        ("Server permits live trading",server_settings().live_trading_enabled),
        ("Today's Kite session is valid",bool(row[0])),
        ("Registered static IP verified",bool(cfg.get("ip_checked"))),
        ("V1 order authority revoked",bool(cfg.get("v1_fenced"))),
        ("Recent broker reconciliation",bool(matched and 0<=(now-matched).total_seconds()<=60
         and not db.execute("SELECT 1 FROM recon_blocks WHERE client_id=? AND mode='live' LIMIT 1",(client,)).fetchone())),
        ("Account daily loss limit policy set",bool(db.execute("SELECT 1 FROM account_limits WHERE client_id=? AND (daily_loss>0 OR daily_loss_disabled)",(client,)).fetchone()))]


def header(db, client):
    role=authorize(db,client)
    scope=db.execute("SELECT mode FROM accounts WHERE client_id=?",(client,)).fetchone()
    cfg=db.execute("SELECT * FROM mode_settings WHERE client_id=?",(client,)).fetchone() or {}
    return dict(client=client,role=role,mode=scope["mode"],rev=cfg.get("rev",0),cfg=cfg,
        people_count=db.execute("SELECT count(*) FROM memberships WHERE client_id=?",(client,)).fetchone()[0],
        accounts=[r[0] for r in db.execute("SELECT client_id FROM accounts ORDER BY client_id")],
        strategy=session.get("console_strategy","all"),names=NAMES,pages=PAGES,stamp=stamp,rupees=rupees)


def overview(section="desk"):
    with transaction() as db:
        rows=[r[0] for r in db.execute("SELECT client_id FROM accounts ORDER BY client_id")]
        if not rows:
            from account_access import account_index
            return account_index()
        client=request.args.get("account") or (session.get("desk_account") if session.get("desk_account") in rows else rows[0])
        authorize(db,client)
    return page(client,section)


@console.get("/desk/positions")
def selected_positions():
    return overview("positions")


@console.get("/desk/<client>/go-live/checks")
def live_checks(client):
    with transaction() as db:
        role = authorize(db, client)
        cfg = db.execute("SELECT * FROM mode_settings WHERE client_id=?", (client,)).fetchone() or {}
        mode = db.execute("SELECT mode FROM accounts WHERE client_id=?", (client,)).fetchone()[0]
        instances = db.execute("SELECT id, revision FROM instances WHERE client_id=?", (client,)).fetchall()
        return {
            "checks": dict(checks(db, client, cfg)),
            "member_can_confirm": role == "full" and mode == "paper",
            "revision": cfg.get("rev", 0),
            "instances": {str(row["id"]): row["revision"] for row in instances},
            "matched": stamp(cfg.get("matched")),
        }


@console.get("/desk/<client>/<section>")
def page(client,section):
    if section not in PAGES:
        abort(404)
    selection=request.args.get("strategy",session.get("console_strategy","all"))
    if selection not in {"all",*NAMES}:
        abort(400)
    session.update(desk_account=client,console_strategy=selection)
    with transaction() as db:
        from engine_v2.strategies.iron_condor.policy import Condor
        model=header(db,client)
        model["settings_schema"]=Condor.settings_schema
        model["now"]=datetime.now(timezone.utc)
        model.update(section=section,title=PAGES[section],checks=checks(db,client,model["cfg"]))
        instances=db.execute("""SELECT i.*, coalesce(s.health,'STOPPED') AS health,s.heartbeat,
                (SELECT count(*) FROM trade_positions p WHERE p.instance_id=i.id AND p.state<>'CLOSED') AS opens,
                (SELECT count(DISTINCT (e.at_time AT TIME ZONE 'Asia/Kolkata')::date) FROM executions e
                 JOIN trade_positions p ON e.position_id=p.id WHERE p.instance_id=i.id AND e.mode='paper') AS days
                FROM instances i LEFT JOIN runner_state s ON s.instance_id=i.id WHERE i.client_id=? ORDER BY i.id""",(client,)).fetchall()
        model.update(instances=instances,activity=db.execute("""SELECT * FROM runner_events WHERE client_id=?
                ORDER BY at_time DESC LIMIT 30""",(client,)).fetchall())
        filtered=MAP.get(selection)
        model["rows"]=db.execute("""SELECT p.*,i.strategy FROM trade_positions p JOIN instances i ON p.instance_id=i.id
              WHERE p.client_id=? AND (?::text IS NULL OR i.strategy=?) ORDER BY opened DESC LIMIT 100""",(client,filtered,filtered)).fetchall()
        if section == "positions":
            model["leg_rows"] = db.execute("""SELECT p.symbol,p.mode,p.id AS position_id,p.state AS position_state,
                    p.reviewed_rev=p.rev AS reviewed,p.rev,i.revision,g.id AS group_id,g.operation,s.state,s.spec,s.seq,
                    CASE WHEN r.state='WAITING' AND clock_timestamp()>=(r.session_day+r.cutoff) AT TIME ZONE 'Asia/Kolkata'
                         THEN 'EXPIRED' WHEN r.state='RELEASED' THEN g.state ELSE r.state END AS retry_state,
                    r.detail AS retry_detail,r.fixed_strikes_at,r.credit_floor,to_char(r.cutoff,'HH24:MI') AS cutoff_label,
                    r.state IN ('WAITING','EXPIRED') AND r.cutoff=time '14:40' AND r.prior_block IS NULL
                     AND r.session_day=(clock_timestamp() AT TIME ZONE 'Asia/Kolkata')::date
                     AND (clock_timestamp() AT TIME ZONE 'Asia/Kolkata')::time >= time '09:30'
                     AND (clock_timestamp() AT TIME ZONE 'Asia/Kolkata')::time < time '15:15' AS can_extend,
                    (g.created AT TIME ZONE 'Asia/Kolkata')::date=(clock_timestamp() AT TIME ZONE 'Asia/Kolkata')::date
                      AND (clock_timestamp() AT TIME ZONE 'Asia/Kolkata')::time >= time '09:30'
                      AND (clock_timestamp() AT TIME ZONE 'Asia/Kolkata')::time < time '14:40' AS retry_window_open,
                    f.units,f.average,f.at_time,g.created,
                    (SELECT max(at_time) FROM gateway_events ev WHERE ev.client_id=p.client_id
                        AND ev.position_id=p.id AND ev.kind='PARTIAL_ENTRY_REVIEW') AS reviewed_at
                FROM trade_positions p JOIN instances i ON i.id=p.instance_id
                JOIN order_groups g ON g.position_id=p.id JOIN order_steps s ON s.group_id=g.id
                LEFT JOIN entry_retries r ON r.group_id=g.id
                LEFT JOIN LATERAL (SELECT sum(e.units) AS units,
                    sum(abs(e.units)*e.price)/nullif(sum(abs(e.units)),0) AS average,max(e.at_time) AS at_time
                    FROM executions e WHERE e.client_id=p.client_id AND e.mode=p.mode
                    AND e.position_id=p.id AND e.tag=s.tag) f ON true
                WHERE p.client_id=? AND p.state<>'CLOSED' AND (?::text IS NULL OR i.strategy=?)
                ORDER BY p.opened DESC,p.id,g.created,s.seq""",(client,filtered,filtered)).fetchall()
        model["fills"]=db.execute("""SELECT e.*,coalesce(e.fee,c.amount) AS actual_fee,i.strategy FROM executions e LEFT JOIN confirmed_execution_charges c USING(client_id,mode,broker_id,trade_id) JOIN trade_positions p ON p.id=e.position_id
              JOIN instances i ON i.id=p.instance_id WHERE e.client_id=? AND (?::text IS NULL OR i.strategy=?)
              ORDER BY e.at_time DESC LIMIT 100""",(client,filtered,filtered)).fetchall()
        model["orders"]=db.execute("""SELECT s.tag,s.state,s.spec,g.operation,g.created,p.mode FROM order_steps s
          JOIN order_groups g ON g.id=s.group_id JOIN trade_positions p ON p.id=g.position_id JOIN instances i ON i.id=p.instance_id
          WHERE s.client_id=? AND (?::text IS NULL OR i.strategy=?) ORDER BY g.created DESC,s.seq LIMIT 100""",(client,filtered,filtered)).fetchall()
        model["totals"]=db.execute("""SELECT e.mode,CASE WHEN count(coalesce(e.fee,c.amount))=count(*) THEN sum(e.realized-coalesce(e.fee,c.amount)) END AS net,
                 CASE WHEN count(coalesce(e.fee,c.amount))=count(*) THEN sum(coalesce(e.fee,c.amount)) END AS fees,
                 count(*) - count(coalesce(e.fee,c.amount)) AS pending_fees,max(e.at_time) AS last
          FROM executions e LEFT JOIN confirmed_execution_charges c USING(client_id,mode,broker_id,trade_id) JOIN trade_positions p ON p.id=e.position_id JOIN instances i ON i.id=p.instance_id
          WHERE e.client_id=? AND (?::text IS NULL OR i.strategy=?) GROUP BY e.mode""",(client,filtered,filtered)).fetchall()
        model["limits"]=db.execute("SELECT * FROM account_limits WHERE client_id=?",(client,)).fetchone()
        model["live_remaining"]=db.execute("SELECT count(*) FROM trade_positions WHERE client_id=? AND mode='live' AND state<>'CLOSED'",(client,)).fetchone()[0]
        model["messages"]=db.execute("""SELECT detail,at_time FROM member_notifications WHERE client_id=? AND
                    recipient=current_setting('desk.subject') ORDER BY at_time DESC LIMIT 4""",(client,)).fetchall()
        model["runs"]=db.execute("SELECT * FROM lab_runs WHERE client_id=? ORDER BY created DESC LIMIT 100",(client,)).fetchall()
        chosen=request.args.getlist("run")
        model["chosen"]=[r for r in model["runs"] if str(r["id"]) in chosen][:2]
        model["datasets"]=available_data() if section=="lab" else {}
        if section == "lab":
            model["candidates"] = condor_candidates(db, client)
    return render_template("console/page.html",**model)


CANDIDATE_FIELDS = (
    "ordinal", "symbol", "stock_name", "priority", "lots", "lot_month", "original_distance",
    "original_switch_pct", "original_premium_pct", "put_distance", "call_distance", "switch_pct",
    "premium_floor_pct",
)


def condor_candidates(db, client):
    columns = ", ".join(CANDIDATE_FIELDS)
    return db.execute(f"SELECT {columns} FROM condor_candidates WHERE client_id=? ORDER BY priority, ordinal",
                      (client,)).fetchall()


@console.get("/desk/<client>/lab/condor-candidates.csv")
def export_condor_candidates(client):
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(CANDIDATE_FIELDS)
    with transaction() as db:
        authorize(db, client)
        for row in condor_candidates(db, client):
            writer.writerow(row[key] for key in CANDIDATE_FIELDS)
    return Response(output.getvalue(), mimetype="text/csv", headers={
        "Content-Disposition": "attachment; filename=condor-analysis.csv",
        "Cache-Control": "private, no-store",
    })


def available_data():
    from engine_v2.backtest.jobs import dataset
    result={}
    path=os.getenv("DESK_DATASET_ROOT")
    if path and Path(path).is_dir():
        for candidate in sorted(Path(path).iterdir()):
            try:
                if candidate.is_dir():
                    _,_,result[candidate.name]=dataset(path,candidate.name)
            except (OSError,ValueError,KeyError):
                continue
    return result


def outcome(client,section,status,submitted=None,current=None):
    if status=="missing":
        abort(404)
    if status not in ("saved","pending"):
        with transaction() as db:
            return render_template("console/conflict.html",**header(db,client),section=section,
                outcome=status,submitted=submitted,current=current),409
    flash("Saved." if status=="saved" else "Awaiting approval from a second full member.")
    return redirect(url_for("console.page",client=client,section=section),303)


@console.post("/desk/<client>/reviewed-entry/<uuid:group>/fixed-strikes")
def approve_fixed_retry(client, group):
    from engine_v2.settings import server_settings
    with transaction() as db:
        authorize(db, client, True)
        if not server_settings().live_trading_enabled:
            abort(409)
        try:
            position_rev = int(request.form["revision"])
            instance_rev = int(request.form["instance_revision"])
            units = int(request.form["units"])
            floor = Decimal(request.form["credit_floor"])
            cutoff = request.form["cutoff"]
            contracts = request.form.getlist("contract")
            if (not floor.is_finite() or not 0 < floor <= 10**12 or not 0 < units <= 2**31-1
                    or len(contracts) != 4 or cutoff not in ("14:40","15:15")):
                abort(400)
        except (KeyError, ValueError, ArithmeticError):
            abort(400)
        status = db.execute("SELECT approve_fixed_retry(?,?,?,?,?::text[],?,?,?::time)",
                            (client,group,position_rev,instance_rev,contracts,units,floor,cutoff)).fetchone()[0]
    return outcome(client,"positions",status,"Retry the original strikes")


@console.post("/desk/<client>/reviewed-entry/<uuid:group>/extend")
def extend_reviewed_retry(client, group):
    from engine_v2.settings import server_settings
    with transaction() as db:
        authorize(db, client, True)
        if not server_settings().live_trading_enabled:
            abort(409)
        try:
            position_rev = int(request.form["revision"])
            instance_rev = int(request.form["instance_revision"])
        except (KeyError, ValueError):
            abort(400)
        status = db.execute("SELECT extend_reviewed_entry(?,?,?,?)",
                            (client,group,position_rev,instance_rev)).fetchone()[0]
    return outcome(client,"positions",status,"Extend this live entry retry to 15:15 IST")


@console.post("/desk/<client>/reviewed-entry/<uuid:group>")
def reviewed_entry_retry(client, group):
    cancel = request.form.get("action") == "cancel"
    if not cancel and request.form.get("action") != "arm":
        abort(400)
    with transaction() as db:
        authorize(db, client, True)
        try:
            floor = Decimal(request.form.get("credit_floor", "0"))
            units = int(request.form.get("units", "0"))
            revision = int(request.form.get("revision", "0"))
            instance_rev = int(request.form.get("instance_revision", "0"))
        except (ArithmeticError, ValueError):
            abort(400)
        from engine_v2.settings import server_settings
        if not cancel and not server_settings().live_trading_enabled:
            abort(409)
        contracts = request.form.getlist("contract")
        if not cancel and (not floor.is_finite() or floor <= 0 or floor > 10**12 or
                           not 0 < units <= 2**31-1 or len(contracts) != 4):
            abort(400)
        status = db.execute("SELECT request_entry_retry(?,?,?,?,?::text[],?,?,?)",
                            (client,group,revision,instance_rev,contracts,units,floor,cancel)).fetchone()[0]
    return outcome(client,"positions",status,"Reviewed entry retry")


@console.post("/desk/<client>/mode")
def switch_mode(client):
    from engine_v2.settings import server_settings
    target=request.form.get("target")
    if target not in {"paper","live"}:
        abort(400)
    try:
        revision=int(request.form["revision"])
        selected=[UUID(x) for x in request.form.getlist("selected")]
    except (ValueError,KeyError):
        abort(400)
    with transaction() as db:
        authorize(db,client,True)
        if target=="live" and (not server_settings().live_trading_enabled or request.form.get("confirm")!="yes"):
            status="blocked"
        else:
            status=db.execute("SELECT set_mode(?,?,?,?::uuid[])",(client,target,revision,selected)).fetchone()[0]
        current=db.execute("SELECT mode FROM accounts WHERE client_id=?",(client,)).fetchone()[0]
    return outcome(client,"go-live" if target=="live" else "desk",status,target,current)


def inputs():
    from engine_v2.run_instances import parse_settings
    symbols=list(dict.fromkeys(s.strip().upper() for s in request.form.get("symbols","").split(",") if s.strip()))
    if len(symbols)>100 or any(not re.fullmatch(r"[A-Z0-9&.-]{1,40}",s) for s in symbols):
        abort(400)
    try:
        raw=json.loads(request.form.get("settings","{}"))
        if not isinstance(raw,dict):
            raise ValueError
        from engine_v2.strategies.iron_condor.policy import Condor
        for name,(kind,*_) in Condor.settings_schema.items():
            if "setting_"+name in request.form:
                value=request.form["setting_"+name].strip()
                raw[name]=None if not value and kind.startswith("optional") else int(value) if kind=="integer" else value
        parse_settings(raw)
    except (ArithmeticError,TypeError,ValueError):
        abort(400)
    return symbols,raw


@console.post("/desk/<client>/instance")
def instance(client):
    from psycopg.types.json import Jsonb
    action=request.form.get("action","")
    if action not in {"save","create","start","stop"} or request.form.get("strategy","iron_condor")!="iron_condor":
        abort(400)
    symbols,params=inputs()
    try:
        identifier=uuid4() if action=="create" else UUID(request.form["instance"])
        revision=int(request.form.get("revision","0"))
    except (ValueError,KeyError):
        abort(400)
    with transaction() as db:
        authorize(db,client,True)
        status=db.execute("SELECT edit_instance(?,?,?, ?,?::text[],?)",(client,identifier,action,revision,symbols,Jsonb(params))).fetchone()[0]
        latest=db.execute("SELECT revision,symbols,settings FROM instances WHERE client_id=? AND id=?",(client,identifier)).fetchone()
    return outcome(client,"iron-condor" if action in {"save","create"} else "runners",status,
                   {"symbols":symbols,"settings":params,"revision":revision},dict(latest) if latest else None)


@console.post("/desk/<client>/backtest")
def backtest(client):
    from engine_v2.backtest.jobs import code_version
    from psycopg.types.json import Jsonb
    with transaction() as db:
        authorize(db,client,True)
        if request.form.get("action")=="deploy":
            try:
                rid=UUID(request.form["run"])
            except (ValueError,KeyError):
                abort(400)
            row=db.execute("SELECT status,code_version FROM lab_runs WHERE id=? AND client_id=?",(rid,client)).fetchone()
            if not row:
                abort(404)
            if row["status"]!="DONE" or row["code_version"]!=code_version():
                abort(409)
            db.execute("SELECT deploy_lab(?,?)",(rid,uuid4()))
        else:
            selected=available_data()
            name=request.form.get("dataset")
            if name not in selected or request.form.get("strategy")!="iron_condor":
                abort(409)
            symbols,params=inputs()
            try:
                dates=[date.fromisoformat(request.form[k]) for k in ("start","end","unseen")]
                slip=int(request.form["slip"])
            except (ValueError,KeyError):
                abort(400)
            if not dates[0]<dates[2]<=dates[1] or not 0<=slip<=100 or not symbols:
                abort(400)
            if not db.execute("SELECT 1 FROM account_limits WHERE client_id=?",(client,)).fetchone():
                abort(409)
            db.execute("""INSERT INTO lab_runs(id,client_id,strategy,settings,symbols,start_day,end_day,unseen_from,
                       dataset,data_version,code_version,slip_ticks) VALUES(?,?,'iron_condor',?,?,?,?,?,?,?,?,?)""",
                       (uuid4(),client,Jsonb(params),symbols,*dates,name,selected[name],code_version(),slip))
    return outcome(client,"runs","saved")


@console.post("/desk/<client>/limits")
def limits(client):
    try:
        disable_loss = request.form.get("no_daily_loss") == "yes"
        loss = None if disable_loss else Decimal(request.form["loss"])
        broker_capital = request.form.get("broker_capital") == "yes"
        capital = None if broker_capital else Decimal(request.form["capital"])
        count,days,rev=(int(request.form[k]) for k in ("max_open","paper_days","revision"))
        if (capital is not None and (not capital.is_finite() or capital<=0)) or (loss is not None and (not loss.is_finite() or loss<=0)):
            raise ValueError
    except (ValueError,KeyError,ArithmeticError):
        abort(400)
    with transaction() as db:
        authorize(db,client,True)
        status=db.execute("SELECT account_preferences(?,?,?,?,?,?,?,?,?)",
            (client,rev,loss,capital,count,days,"dual" in request.form,disable_loss,broker_capital)).fetchone()[0]
        latest=db.execute("SELECT daily_loss,capital,max_open FROM account_limits WHERE client_id=?",(client,)).fetchone()
    return outcome(client,"positions",status,{"daily_loss":loss,"capital":capital,"max_open":count},dict(latest) if latest else None)
