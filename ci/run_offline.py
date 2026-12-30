"""Run Strategy Desk tests from disposable source-only copies with Linux seccomp."""
import argparse
import ctypes
import ctypes.util
import errno
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
SUITES = ("engine", "legacy", "dashboard", "research")
# The legacy fixtures and configs below contain synthetic test inputs. Never copy
# the workspace wholesale: it also contains broker credentials and trading state.
LEGACY_CONFIGS = ("execution_defaults", "dashboard_charges", "risk", "strategy",
                  "auto_trader", "shifting_condor")
LEGACY_MODULES = ("__init__", "dashboard", "dashboard_helpers", "fetch_bhavcopy",
                  "long_strangle_backtest", "run_auto_trader", "run_excel_backtest",
                  "run_live", "shifting_condor_backtest", "shifting_condor_live",
                  "stock_picker", "strategy_tester")
PATTERNS = {
    "engine": ["engine_v2/**/*.py", "engine_v2/backtest/rates.json", "tests_v2/test_*.py"],
    "dashboard": ["dashboard_v2/*.py", "dashboard_v2/templates/**/*.html",
                  "dashboard_v2/static/*.css", "dashboard_v2/static/*.js",
                  "dashboard_v2/strategy_data/universe.json",
                  "dashboard_v2/strategy_data/butterfly_example.json"],
    "research": ["backtests/cash_momentum/phase1/*.py"],
    "legacy": ([name + ".py" for name in LEGACY_MODULES]
               + [name + "/**/*.py" for name in
                  ("brokers", "cli", "execution", "live", "monitoring", "risk", "storage", "tests", "web")]
               + ["config/" + name + ".yaml" for name in LEGACY_CONFIGS]
               + ["live/nse_sessions_*.json", "web/templates/**/*.html", "web/static/**/*.js",
                  "web/static/**/*.css", "tests/fixtures/pnl/*.csv"]),
}
WORKDIR = {"engine": ".", "legacy": ".", "dashboard": "dashboard_v2",
           "research": "backtests/cash_momentum/phase1"}
TARGET = {"engine": "tests_v2", "legacy": "tests", "dashboard": ".", "research": "."}

# Never record request arguments. Leave evidence even if a test catches the error.
AUDIT = """
import errno, os, sys
def offline(event, args):
    if event in ('socket.connect', 'socket.getaddrinfo', 'socket.gethostbyname',
                 'socket.gethostbyaddr', 'socket.sendto', 'urllib.Request'):
        frame = sys._getframe(1)
        origin = []
        while frame is not None:
            name = os.path.basename(frame.f_code.co_filename)
            if name.endswith('.py') and (frame.f_code.co_filename.startswith(os.environ['HOME']) or name.startswith('test_')):
                origin.append(name + '/' + frame.f_code.co_name)
            frame = frame.f_back
        with open(os.environ['DESK_TEST_VIOLATION'], 'a') as evidence:
            evidence.write(event + ' ' + ' '.join(origin[:6]) + chr(10))
        raise PermissionError(errno.EPERM, 'Offline tests prohibit network access')
sys.addaudithook(offline)
"""


def deny_network():
    library = ctypes.util.find_library("seccomp")
    if not library:
        raise SystemExit("Linux libseccomp is required for offline tests")
    lib = ctypes.CDLL(library)
    ptr, uint, integer = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int
    lib.seccomp_init.argtypes = [uint]
    lib.seccomp_init.restype = ptr
    lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    lib.seccomp_rule_add.argtypes = [ptr, uint, integer, ctypes.c_uint]
    lib.seccomp_load.argtypes = [ptr]
    lib.seccomp_release.argtypes = [ptr]
    ctx = lib.seccomp_init(0x7FFF0000)  # SCMP_ACT_ALLOW
    if not ctx:
        raise SystemExit("Could not initialize network isolation")
    try:
        for name in (b"socket", b"connect", b"io_uring_setup"):
            number = lib.seccomp_syscall_resolve_name(name)
            if number < 0 or lib.seccomp_rule_add(ctx, 0x00050000 | errno.EPERM, number, 0):
                raise SystemExit("Could not install network isolation")
        if lib.seccomp_load(ctx):
            raise SystemExit("Kernel refused the offline test filter")
    finally:
        lib.seccomp_release(ctx)


def copy_suite(suite, directory):
    for pattern in PATTERNS[suite]:
        for source in ROOT.glob(pattern):
            if source.resolve() != source or not source.is_file():
                raise ValueError("Unexpected test input path")
            dest = directory / source.relative_to(ROOT)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, dest)
    cwd = directory / WORKDIR[suite]
    if not any((cwd / TARGET[suite]).glob("test_*.py")):
        raise SystemExit(f"Required {suite} suite is absent")
    return cwd


def run_suite(suite, interpreter, user_base):
    with tempfile.TemporaryDirectory(prefix="desk-offline-") as scratch:
        work = Path(scratch)
        cwd = copy_suite(suite, work)
        (work / "data").mkdir(exist_ok=True)
        (work / "sitecustomize.py").write_text(AUDIT)
        evidence = work / "network-attempt"
        env = {"PATH": os.defpath, "HOME": scratch, "TMPDIR": scratch,
               "TZ": "Asia/Kolkata", "PYTHONPATH": os.pathsep.join((scratch, str(cwd))),
               "PYTHONDONTWRITEBYTECODE": "1", "DESK_TEST_VIOLATION": str(evidence)}
        if user_base:
            env["PYTHONUSERBASE"] = user_base
        args = [interpreter, "-B", "-m", "pytest", TARGET[suite], "-q",
                "--tb=no", "--disable-warnings", "-p", "no:cacheprovider"]
        try:
            result = subprocess.run(args, cwd=cwd, env=env, text=True, timeout=300,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        except subprocess.TimeoutExpired:
            print(f"{suite}: exceeded the 5-minute test timeout")
            return False
        # Raw output from older application tests can contain credentials on failure.
        summary = re.findall(r"^(?:\d+ (?:passed|failed|error[s]?|skipped|warnings?)[, ]*)+in [\d.]+s$",
                             result.stdout, re.MULTILINE)
        failures = re.findall(r"^(?:FAILED|ERROR) [\w./-]+(?:::[\w]+)*", result.stdout, re.MULTILINE)
        print(f"{suite}: {summary[-1] if summary else 'no test summary'}", flush=True)
        for failure in failures:
            print(failure)
        if evidence.exists():
            print(f"{suite}: prohibited network attempt")
            for origin in sorted(set(evidence.read_text().splitlines()))[:10]:
                print(origin)
            return False
        return result.returncode == 0 and bool(summary)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", action="append", choices=SUITES,
                        help="Repeat to select suites. Default runs all four.")
    parser.add_argument("--user-base", help="Optional preinstalled Python user package directory")
    for suite in SUITES:
        parser.add_argument(f"--{suite}-python", default=sys.executable)
    args = parser.parse_args()
    deny_network()  # Inherited across every fork/exec, before importing any application code.
    results = [run_suite(suite, getattr(args, suite + "_python"), args.user_base)
               for suite in args.suite or SUITES]
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
