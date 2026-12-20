"""How many queries Fuseki has in flight under browl's load, from Fuseki's own log.

Fuseki logs a request's start (`[id] POST ...`) and its end (`[id] 200 OK (n ms)`), each when it happens, so walking
the log in order and counting the requests started but not ended gives the number in flight at each start: the
concurrency each new query met. For each level, runs pageload.py's `browl-page` from N clients for the given seconds
and reads the log from just before.

Usage (from the repo root, the stack up: p24b.sh):
    poetry run python research/P-24b/inflight.py [--levels 1 2 4] [--seconds 20] [--label L]
Appends one JSON line per level to research/P-24b/data/inflight.jsonl.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
START = re.compile(r"\[(\d+)\] (?:POST|GET) ")
END = re.compile(r"\[(\d+)\] \d{3} ")


def inflight(log: str) -> Counter[int]:
    """The number of other requests in flight when each request started."""
    open_ids: set[str] = set()
    seen: Counter[int] = Counter()
    for line in log.splitlines():
        if m := START.search(line):
            seen[len(open_ids)] += 1
            open_ids.add(m[1])
        elif (m := END.search(line)) and m[1] in open_ids:
            open_ids.discard(m[1])
    return seen


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--levels", type=int, nargs="+", default=[1, 2, 4])
    parser.add_argument("--seconds", type=int, default=20)
    parser.add_argument("--label", default="")
    args = parser.parse_args()
    env = os.environ | {"BROWL_URL": f"http://localhost:{os.environ.get('P24B_PORT', '8001')}"}
    for clients in args.levels:
        since = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        cmd = [sys.executable, str(HERE / "pageload.py"), "browl-page", "radlex", str(clients), str(args.seconds)]
        result = json.loads(
            subprocess.run(
                [*cmd, str(HERE / "data" / "iris.txt"), "inflight"], env=env, capture_output=True, text=True, check=True
            ).stdout
        )
        time.sleep(1)
        log = subprocess.run(  # both streams in one, in order
            ["docker", "logs", "--since", since, "browl-p24b-fuseki-1"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            check=True,
        )
        seen = inflight(log.stdout)
        n = sum(seen.values())
        mean = sum(k * v for k, v in seen.items()) / n
        dist = {k: round(100 * v / n, 1) for k, v in sorted(seen.items())}
        line = json.dumps(
            {
                "label": args.label,
                "clients": clients,
                "pages": result["pages"],
                "queries": n,
                "queries_per_page": round(n / result["pages"], 1),
                "others_in_flight_mean": round(mean, 2),
                "others_in_flight_pct": dist,
            }
        )
        print(line, flush=True)
        with open(HERE / "data" / "inflight.jsonl", "a") as f:
            f.write(line + "\n")


if __name__ == "__main__":
    main()
