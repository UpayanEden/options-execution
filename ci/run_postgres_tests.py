"""Run PostgreSQL integration tests in a disposable cluster with TCP disabled."""
import ctypes
import ctypes.util
import errno
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def unix_sockets_only():
    class Compare(ctypes.Structure):
        _fields_ = [("arg",ctypes.c_uint),("op",ctypes.c_uint),
                    ("value",ctypes.c_uint64),("second",ctypes.c_uint64)]
    lib = ctypes.CDLL(ctypes.util.find_library("seccomp") or "libseccomp.so.2")
    ptr = ctypes.c_void_p
    lib.seccomp_init.argtypes = [ctypes.c_uint32]
    lib.seccomp_init.restype = ptr
    lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    lib.seccomp_rule_add_array.argtypes = [ptr,ctypes.c_uint32,ctypes.c_int,ctypes.c_uint,ctypes.POINTER(Compare)]
    lib.seccomp_load.argtypes = lib.seccomp_release.argtypes = [ptr]
    ctx = lib.seccomp_init(0x7fff0000)
    if not ctx:
        raise RuntimeError("Could not initialize isolation")
    try:
        for name, test in [(b"socket",Compare(0,1,socket.AF_UNIX,0)),(b"io_uring_setup",None)]:
            nr=lib.seccomp_syscall_resolve_name(name)
            if nr<0 or lib.seccomp_rule_add_array(ctx,0x50000|errno.EPERM,nr,int(test is not None),ctypes.byref(test) if test is not None else None):
                raise RuntimeError("Could not restrict network")
        if lib.seccomp_load(ctx):
            raise RuntimeError("Kernel refused isolation")
    finally:
        lib.seccomp_release(ctx)
    for family in (socket.AF_INET,socket.AF_INET6):
        try:
            with socket.socket(family):
                raise RuntimeError("Internet socket remained available")
        except PermissionError:
            pass


def main():
    unix_sockets_only()
    bins = Path(subprocess.check_output(["pg_config","--bindir"],text=True).strip())
    with tempfile.TemporaryDirectory(prefix="desk-pg-") as root:
        location=Path(root)
        env={"PATH":os.defpath,"HOME":root,"TZ":"Asia/Kolkata","PYTHONDONTWRITEBYTECODE":"1",
             "PYTHONPATH":str(ROOT),"TMPDIR":root,"PYTEST_DISABLE_PLUGIN_AUTOLOAD":"1"}
        if os.getenv("DESK_TEST_PYTHONPATH"):
            env["PYTHONPATH"] += os.pathsep + os.environ["DESK_TEST_PYTHONPATH"]
        def run(args, **kwargs):
            return subprocess.run(args,env=env,check=True,**kwargs)
        run([bins/"initdb","-D",location/"pg","-U","desk_admin","--no-locale","-E","UTF8","-A","trust"],stdout=subprocess.DEVNULL)
        ctl=[bins/"pg_ctl","-D",location/"pg"]
        run([*ctl,"-l",location/"db.log","-o",f"-k {root} -c listen_addresses='' -c unix_socket_permissions=0700","start"],stdout=subprocess.DEVNULL)
        try:
            psql=[bins/"psql","-X","-v","ON_ERROR_STOP=1","-d","postgres","-U","desk_admin","-h",root]
            for migration in sorted((ROOT/"dashboard_v2/migrations").glob("*.sql")):
                run([*psql,"-f",migration],stdout=subprocess.DEVNULL)
            run([*psql,"-c","CREATE USER desk_web_test; GRANT desk_runtime TO desk_web_test;"],stdout=subprocess.DEVNULL)
            env["DESK_TEST_ADMIN"]=f"host={root} dbname=postgres user=desk_admin"
            env["DESK_DATABASE_URL"]=f"host={root} dbname=postgres user=desk_web_test"
            result=subprocess.run([sys.executable,"-m","pytest","-q","-p","no:cacheprovider",str(ROOT/"tests_postgres"),*sys.argv[1:]],
                                  cwd=root,env=env)
            if result.returncode:
                return result.returncode
            # Restore the populated database, including policies, grants, sequences and fills.
            connection=["-h",root,"-U","desk_admin"]
            archive=location/"verified.dump"
            run([bins/"pg_dump",*connection,"-Fc","-f",archive,"postgres"])
            run([bins/"createdb",*connection,"restore_check"])
            run([bins/"pg_restore",*connection,"--exit-on-error","-d","restore_check",archive])
            def snapshot(database):
                def query(statement):
                    return run([bins/"psql",*connection,"-XAt","-d",database,"-c",statement],
                               capture_output=True,text=True).stdout.splitlines()
                tables=query("SELECT quote_ident(tablename) FROM pg_tables WHERE schemaname='desk_v2' ORDER BY tablename")
                return {name:query(f"SELECT count(*), md5(coalesce(string_agg(row_data, '' ORDER BY row_data), '')) "
                                   f"FROM (SELECT to_jsonb(t)::text AS row_data FROM desk_v2.{name} t) rows")
                        for name in tables}
            original=snapshot("postgres")
            if not original or original!=snapshot("restore_check"):
                raise RuntimeError("Restored account and trading data differ")
            print(f"PostgreSQL restore verified across {len(original)} populated or empty tables.")
            return 0
        finally:
            run([*ctl,"-m","fast","stop"],stdout=subprocess.DEVNULL)


if __name__ == "__main__":
    sys.exit(main())
