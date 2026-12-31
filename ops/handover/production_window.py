"""Run on V2. One encrypted channel reaches only the V1 retirement program after authentication."""
import argparse
from datetime import date, datetime, time
import json
import os
from pathlib import Path
import select
import subprocess
import time as clock

from cutover import cutover, flat, IST


def run(args):
    target=datetime.combine(args.day,time(15,32),IST)
    if datetime.now(IST).date()!=args.day:
        raise ValueError("Outside intended handover day")
    ssh=["ssh","-T","-S","none","-o","ControlMaster=no","-o","StrictHostKeyChecking=yes",
         "-o","UserKnownHostsFile="+str(args.known_hosts),"-o","ServerAliveInterval=20",
         "-o","ServerAliveCountMax=3","-o","NumberOfPasswordPrompts=1","-o","ConnectTimeout=8",
         args.v1,"python3 /var/backups/strategy-desk-handover/window-20261231/window_channel.py"]
    with subprocess.Popen(ssh,stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True,bufsize=1) as channel:
        def old_action(op,proof=None):
            channel.stdin.write(json.dumps(dict(op=op,proof=proof))+"\n")
            channel.stdin.flush()
            if not select.select([channel.stdout],[],[],105)[0]:
                raise RuntimeError("V1 verification timed out")
            answer=json.loads(channel.stdout.readline())
            if answer.get("ok") is not True:
                raise RuntimeError("V1 retirement check blocked")
            return answer["detail"]
        try:
            cutover(None,old_action,args.day,True)
            # Once SSH has authenticated, preserve results independently of the setup terminal.
            log=Path(__file__).resolve().parent/"retirement.log"
            fd=os.open(log,os.O_WRONLY|os.O_CREAT|os.O_APPEND,0o600)
            os.dup2(fd,1)
            os.dup2(fd,2)
            os.close(fd)
            print("ARMED FOR",target.isoformat(),flush=True)
            while datetime.now(IST)<target:
                if channel.poll() is not None:
                    raise RuntimeError("V1 verification channel closed")
                clock.sleep(min(45,max(0,(target-datetime.now(IST)).total_seconds())))
            for _ in range(25):
                if flat(None):
                    break
                clock.sleep(10)
            cutover(None,old_action,args.day,False)
        finally:
            channel.stdin.close()
            try:
                channel.wait(timeout=5)
            except subprocess.TimeoutExpired:
                channel.terminate()


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--day",type=date.fromisoformat,required=True)
    p.add_argument("--known-hosts",type=Path,required=True)
    p.add_argument("--v1",required=True)
    run(p.parse_args())
