"""Build the account dashboard from an explicit source-only archive on the local Docker socket."""
from pathlib import Path
import subprocess
import tarfile
import tempfile

ROOT=Path(__file__).resolve().parents[1]
MODULES=("app","zerodha_accounts","strategies","strategy_book","account_monitor","runner",
         "runner_session","paper","pgstore","account_access","desk_console","stream_prices","market_service")


def main():
    files=[ROOT/"dashboard_v2"/(module+".py") for module in MODULES]
    files.extend(ROOT/"dashboard_v2"/name for name in ("requirements.txt","strategy_data/universe.json",
                 "strategy_data/butterfly_example.json","static/fonts/IBMPlexSans.ttf","static/fonts/OFL.txt"))
    for pattern in ("engine_v2/**/*.py","engine_v2/backtest/rates.json","dashboard_v2/static/*.css",
                    "dashboard_v2/static/*.js","dashboard_v2/templates/**/*.html"):
        files.extend(sorted(ROOT.glob(pattern)))
    with tempfile.TemporaryFile() as source:
        with tarfile.open(fileobj=source,mode="w:gz",format=tarfile.GNU_FORMAT) as out:
            out.add(ROOT/"dashboard_v2/Dockerfile.account",arcname="Dockerfile",recursive=False)
            for file in files:
                if not file.is_file() or file.resolve()!=file:
                    raise ValueError("Invalid build input")
                out.add(file,arcname=file.relative_to(ROOT),recursive=False)
        print(f"Dashboard source archive: {len(files)} files, {source.tell()} bytes",flush=True)
        source.seek(0)
        subprocess.run(["docker","--host","unix:///var/run/docker.sock","build","-t","strategy-desk-account:local","-"],
                       stdin=source,check=True)


if __name__=="__main__":
    main()
