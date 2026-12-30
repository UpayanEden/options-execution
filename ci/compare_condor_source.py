"""Offline differential test against the fingerprinted V1 server strike helper."""
from datetime import date
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
import sys

from run_offline import deny_network

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from engine_v2.strategies.iron_condor.policy import Settings, entry_strikes


def main(reference):
    deny_network()
    source = (Path(reference) / "live/spread_strikes.py").read_bytes()
    if sha256(source).hexdigest() != "60b48e4791edc3f290a5df87e4e786dfb0894b2b8172e3cdfa7433d9e243acce":
        raise SystemExit("Source differs from the audited server image")
    namespace = {}
    exec(compile(source, "fingerprinted_v1_spread_strikes", "exec"), namespace)
    chain = [Decimal(k) for k in range(60, 151, 5)]
    count = 0
    for spot in (70, 93.75, 99.99, 100, 100.01, 110, 120, 149):
        for distance in (0, 1, 2.5, 5, 9.75):
            for fixed in (None, 3, 5, 10):
                settings = Settings(put_distance=Decimal(str(distance)), call_distance=Decimal(str(distance)),
                                    wing_points=None if fixed is None else Decimal(fixed))
                expected = []
                try:
                    for sign, kind in ((-1,"PE"), (1,"CE")):
                        expected.extend(namespace["spread_strikes"](spot*(1+sign*distance/100), list(map(float,chain)),
                                        kind, spot*2/100, fixed))
                except namespace["WingStrikeUnavailable"]:
                    expected = None
                actual = entry_strikes(Decimal(str(spot)), settings, chain, chain)
                normalized = None if expected is None else tuple(Decimal(str(x)) for x in expected)
                if actual != normalized:
                    raise SystemExit("V1 and V2 selected different strikes")
                count += 1
    print(f"{count} synthetic strike cases matched the fingerprinted V1 server module.")


if __name__ == "__main__":
    main(sys.argv[1])
