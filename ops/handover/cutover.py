"""One-time, after-close V1 retirement. Uses existing authenticated SSH sessions. Never starts trading."""
import argparse
from datetime import date, datetime, time
from pathlib import Path
import subprocess
import time as clock
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
IST = ZoneInfo("Asia/Kolkata")
READ_DB = """set -eu
db=$(cat "$(cat /opt/strategy-desk-main/candidate)/database")
docker exec -i desk-main-postgres psql -XqAt -v ON_ERROR_STOP=1 -U postgres -d "$db"
"""


def remote(host, command, data=None):
    args=[*host,command] if host else ["/bin/bash","-ec",command]
    result = subprocess.run(args,input=data,text=True,capture_output=True,timeout=100)
    if result.returncode:
        raise RuntimeError("Remote verification failed, exit "+str(result.returncode))
    return result.stdout.strip()


def flat(v2, after=None):
    query = (HERE/"flat_account.sql").read_text()
    if after is not None:
        query = query.replace("AND m.asof::timestamptz>a.renewed_at",
                              f"AND least(m.asof::timestamptz,s.updated::timestamptz)>to_timestamp({float(after)}) AND m.asof::timestamptz>a.renewed_at")
    return remote(v2,READ_DB,query)=="FLAT_AND_CURRENT"


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--day",type=date.fromisoformat,required=True)
    parser.add_argument("--v1",required=True)
    parser.add_argument("--v2",required=True)
    parser.add_argument("--v1-control",required=True)
    parser.add_argument("--v2-control",required=True)
    parser.add_argument("--v2-known-hosts",required=True)
    parser.add_argument("--check-only",action="store_true")
    parser.add_argument("--intraday",action="store_true",help="Use explicit same-day operator authorization")
    args=parser.parse_args()
    ssh=["ssh","-o","BatchMode=yes","-o","StrictHostKeyChecking=yes","-o","ConnectTimeout=5"]
    old=[*ssh,"-S",args.v1_control,args.v1]
    new=[*ssh,"-S",args.v2_control,"-o","UserKnownHostsFile="+args.v2_known_hosts,args.v2]
    retire=(HERE/"retire_v1.py").read_text()
    def old_action(op,proof=None):
        suffix=f" --proof-time {proof}" if proof is not None else ""
        if args.intraday and op=="retire":
            suffix+=" --intraday-date "+args.day.isoformat()
        return remote(old,"python3 - "+op+suffix,retire)
    cutover(new,old_action,args.day,args.check_only,intraday=args.intraday)


def cutover(new,old_action,day,check_only,*,intraday=False):
    local=datetime.now(IST)
    if local.date()!=day:
        raise RuntimeError("Handover date differs")
    old_action("inspect")
    if intraday:
        observed_after=clock.time()
        for _ in range(32):
            if flat(new,after=observed_after):
                break
            clock.sleep(7)
        else:
            raise RuntimeError("No fresh flat-account confirmation after the intraday request")
    elif not flat(new):
        raise RuntimeError("Current journal cannot verify a flat account with no outstanding orders")
    health=remote(new,"docker inspect -f '{{.State.Health.Status}}' desk-main-strategy-worker")
    if health!="healthy":
        raise RuntimeError("V2 supervisor unavailable")
    if check_only:
        print("V1 prerequisites verified; both journal snapshots current and flat; production supervisor healthy.",flush=True)
        return
    if not intraday and not time(15,31)<=local.time()<time(18):
        raise RuntimeError("Outside permitted after-close freeze window")
    # The worker must still be booted without live dispatch capability.
    remote(new, """docker exec desk-main-strategy-worker python -c 'import json,time; s=json.load(open("/tmp/supervisor.json")); assert not s["live_dispatch_enabled"] and s["desired"]==0 and 0<=time.time()-s["timestamp"]<12'""")
    proof=clock.time()
    if not flat(new,after=proof-30 if intraday else None):
        raise RuntimeError("Positions or orders changed")
    print(old_action("retire",proof),flush=True)
    remote(new,"systemctl disable --now strategy-session-link.service && ! systemctl is-active --quiet strategy-session-link.service")
    fenced_at=clock.time()
    old_action("verify")
    for _ in range(36):
        if flat(new,after=fenced_at):
            break
        clock.sleep(10)
    else:
        raise RuntimeError("V1 stopped; post-freeze broker journal has not confirmed flat")
    old_action("verify")
    # The coordinator certifies only the V1 fence. The trading gateway still owns admission.
    out=remote(new,READ_DB,"""BEGIN;
      SET LOCAL search_path=desk_v2,pg_catalog;
      SELECT set_config('desk.subject','operator:verified-v1-retirement',true);
      SELECT pg_advisory_xact_lock(hashtextextended('desk-gateway/'||client_id,29)) FROM accounts;
      WITH saved AS (UPDATE mode_settings s SET v1_fenced=clock_timestamp(),matched=NULL,rev=rev+1 FROM accounts a
        WHERE a.client_id=s.client_id AND a.mode='paper' AND s.v1_fenced IS NULL AND NOT EXISTS(
          SELECT FROM instances i WHERE i.client_id=a.client_id AND (enabled OR approved_live)) RETURNING s.client_id)
      SELECT count(*) FROM saved;
      COMMIT;""")
    if out.splitlines()[-1:]!=["1"]:
        raise RuntimeError("Retirement completed; account fence marker needs review")
    print("Post-freeze broker observations verified. V1 fence recorded. Account remains in Paper.",flush=True)


if __name__=="__main__":
    main()
