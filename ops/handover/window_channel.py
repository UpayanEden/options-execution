"""A single authenticated SSH command for the V1 retirement window. No shell or arbitrary commands."""
import json
import math
from pathlib import Path
import subprocess
import sys

SCRIPT=Path(__file__).with_name("retire_v1.py")


def main():
    for line in sys.stdin:
        try:
            if len(line)>256:
                raise ValueError()
            q=json.loads(line)
            op=q["op"]
            if op not in ("inspect","retire","verify"):
                raise ValueError()
            args=[sys.executable,str(SCRIPT),op]
            if op=="retire":
                proof=q.get("proof")
                if type(proof) not in (int,float) or not math.isfinite(proof):
                    raise ValueError()
                args.extend(["--proof-time",str(proof)])
            result=subprocess.run(args,capture_output=True,text=True,timeout=100)
            print(json.dumps(dict(ok=result.returncode==0,detail=result.stdout.strip() if result.returncode==0 else "V1 retirement check blocked")),flush=True)
        except Exception:
            print('{"ok":false,"detail":"Invalid retirement request"}',flush=True)


if __name__=="__main__":
    main()
