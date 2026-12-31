"""Retire the installed V1 writers after a fresh account-flat attestation from the coordinator."""
import argparse
from contextlib import closing
from datetime import datetime, time, timezone
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
from zoneinfo import ZoneInfo

BASE = Path("/opt/options-execution")
CREDS = BASE/"config/credentials.env"
SYSTEM = Path("/etc/systemd/system")
ARCHIVES = Path("/var/backups/strategy-desk-handover")
UNITS = ("strategy-desk-session.socket","strategy-desk-session@.service","condor-premium-exit.service")


def command(*argv, check=True):
    result = subprocess.run(argv,capture_output=True,timeout=40)
    if check and result.returncode:
        raise RuntimeError("V1 retirement command failed: " + argv[0])
    return result


def preflight():
    web = json.loads(command("docker","inspect","options-web").stdout)[0]
    if web["State"]["Status"]!="exited":
        raise ValueError("The V1 application is running")
    if not any(m["Type"]=="bind" and m["Source"]==str(CREDS) and m["Destination"]=="/app/config/credentials.env" for m in web["Mounts"]):
        raise ValueError("Required V1 mount has changed")
    if CREDS.is_symlink() or not CREDS.is_file() or not all((SYSTEM/u).is_file() and not (SYSTEM/u).is_symlink() for u in UNITS):
        raise ValueError("V1 configuration differs from the verified installation")
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            args = (proc/"cmdline").read_bytes().split(b"\0")
        except (FileNotFoundError,PermissionError,ProcessLookupError):
            continue
        if any(Path(os.fsdecode(a)).name in {"condor_runner.py","shifting_condor_live.py","recon_cli.py","shift_monitor.py"} for a in args):
            raise ValueError("An independent V1 trading process is running")
    return web


def backup(folder):
    def digest(conn):
        h = hashlib.sha256()
        for line in conn.iterdump():
            h.update(line.encode()+b"\0")
        return h.digest()
    with closing(sqlite3.connect((BASE/"data/live_state.db").as_uri()+"?mode=ro",uri=True)) as src, closing(sqlite3.connect(folder/"ledger.sqlite3")) as archive, closing(sqlite3.connect(":memory:")) as restored:
        src.execute("BEGIN")
        src.execute("SELECT count(*) FROM positions").fetchone()
        src.backup(archive)
        archive.backup(restored)
        if restored.execute("PRAGMA integrity_check").fetchone()!=("ok",) or restored.execute("PRAGMA foreign_key_check").fetchall() or digest(src)!=digest(restored):
            raise ValueError("Ledger restore failed")


def retired():
    # Independently verify a real Docker bind-mount attempt without launching any V1 executable.
    web = json.loads(command("docker","inspect","options-web").stdout)[0]
    if web["State"]["Status"]!="exited" or web["HostConfig"]["RestartPolicy"]["Name"]!="no":
        raise ValueError("Old container is restartable")
    for unit in UNITS:
        if os.readlink(SYSTEM/unit)!="/dev/null":
            raise ValueError("An old writer can start")
    if any(command("systemctl","is-active","--quiet",u,check=False).returncode==0 for u in (UNITS[0],UNITS[2])):
        raise ValueError("V1 receiver or writer still active")
    try:
        CREDS.stat()
    except OSError as exc:
        if exc.errno!=errno.ELOOP:
            raise
    else:
        raise ValueError("V1 can reopen its credential mount")
    probe = command("docker","run","--pull","never","--rm","--network","none","--read-only","--cap-drop","ALL",
                    "--entrypoint","/bin/true","--mount",f"type=bind,src={CREDS},dst=/app/config/credentials.env,readonly",web["Image"],check=False)
    if probe.returncode!=125 or not any(v in probe.stderr.lower() for v in (b"too many levels",b"symlink",b"source path does not exist")):
        raise ValueError("Docker mount fence was not verified")


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action",choices=("inspect","retire","verify"))
    parser.add_argument("--proof-time",type=float)
    parser.add_argument("--intraday-date",type=str,help="Operator-authorized exception for this one date")
    args=parser.parse_args()
    if args.action=="verify":
        retired()
        print("V1 writer and token receiver fenced")
        return
    web=preflight()
    if args.action=="inspect":
        print("V1 required bind, stopped web container and writer unit files verified")
        return
    now=datetime.now(timezone.utc)
    local=now.astimezone(ZoneInfo("Asia/Kolkata"))
    authorized_window=time(15,31)<=local.time()<time(18) or args.intraday_date==local.date().isoformat()
    if not authorized_window or args.proof_time is None or not 0<=now.timestamp()-args.proof_time<30:
        raise ValueError("After-close window and current flat-account proof required")
    os.umask(0o077)
    ARCHIVES.mkdir(exist_ok=True,mode=0o700,parents=True)
    if ARCHIVES.stat().st_uid or ARCHIVES.stat().st_mode & 0o077:
        raise ValueError("Backup directory is not private")
    with (ARCHIVES/"retirement.lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        archive=Path(tempfile.mkdtemp(dir=ARCHIVES,prefix="v1-retired-"))
        backup(archive)
        # Store the original unit files, credential and restart policy in a root-only directory.
        states={unit:command("systemctl","is-enabled",unit,check=False).stdout.decode().strip() for unit in UNITS}
        (archive/"prior.json").write_text(json.dumps(dict(units=states,restart=web["HostConfig"]["RestartPolicy"],image=web["Image"])))
        if datetime.now(timezone.utc).timestamp()-args.proof_time>=30:
            raise ValueError("Renew the pre-freeze account observation")
        command("systemctl","stop",UNITS[0],UNITS[2])
        active=command("systemctl","list-units","--no-legend","--plain","--state=active,activating",
                       "strategy-desk-session@*.service").stdout.decode().splitlines()
        for row in active:
            instance=row.split()[0]
            if not instance.startswith("strategy-desk-session@") or not instance.endswith(".service"):
                raise ValueError("Unexpected token receiver unit")
            command("systemctl","stop",instance)
        for unit in UNITS:
            if states[unit]=="enabled":
                command("systemctl","disable",unit)
            (SYSTEM/unit).rename(archive/unit)
            (SYSTEM/unit).symlink_to("/dev/null")
        command("systemctl","daemon-reload")
        command("docker","update","--restart=no","options-web")
        CREDS.rename(archive/"credentials.env")
        # Both host-side config loads and restarting the original container now fail at path resolution.
        CREDS.symlink_to(CREDS.name)
        retired()
        (archive/"verified.utc").write_text(datetime.now(timezone.utc).isoformat())
        print("V1 disabled and verified. Recovery directory",archive)


if __name__=="__main__":
    main()
