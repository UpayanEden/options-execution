"""Batch/pipe entry point for the read-only options price recorder."""
import argparse
from contextlib import nullcontext
import json
from pathlib import Path
import sqlite3
import sys

from engine_v2.core.market_data.recorder import record
from engine_v2.simulated_session import simulated_day


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--simulate", action="store_true")
    source.add_argument("--input", metavar="FILE", help="Read a JSONL feed file, or - for stdin")
    parser.add_argument("--database", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.simulate:
            stream = nullcontext(json.dumps(event) for event in simulated_day())
        elif args.input == "-":
            stream = nullcontext(sys.stdin)
        else:
            stream = Path(args.input).open(encoding="utf-8")
        with stream as lines:
            result = record(lines, args.database)
    except (ValueError, sqlite3.Error, OSError) as error:
        # Parser exceptions can include sensitive input. Emit only the category.
        parser.exit(1, f"Recording failed ({type(error).__name__}). Check the feed and storage.\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
