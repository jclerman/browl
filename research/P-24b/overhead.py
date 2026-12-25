"""What a SPARQL request to Fuseki costs apart from running its query: turnaround and CPU, on both sides.

Runs browl's own client (`browl.fuseki.FusekiClient`) in the app container, sending one request at a time, nothing
else running, for each variant:

- `trivial`: `SELECT ?x WHERE { } LIMIT 0`, which matches nothing: a request's fixed cost.
- `trivial+comments`: the same, after `entity-value-annotations.rq`'s comments and browl's PREFIXES, so as long as a
  real query: what the text's size adds (encoding, sending, parsing, Fuseki's logging).
- each of the five Overview queries that take most of Fuseki's time (#334), filled for --n entities from the sample,
  sent as browl sends it (SELECT or CONSTRUCT, the dataset's own graph).

For each: the turnaround browl sees (build the request to the last row read), p50 and p95; the client's CPU per request
(the process's CPU time over the loop); and Fuseki's CPU per request, from its cgroup's `cpu.stat` around the variant.

Usage (from the repo root, the stack up: p24b.sh, nothing else using it):
    poetry run python research/P-24b/overhead.py [--n 400] [--trivial 2000] [--label L]
Appends one JSON line per variant to research/P-24b/data/overhead.jsonl.
"""

import argparse
import json
import subprocess
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
APP, FUSEKI = "browl-p24b-app-1", "browl-p24b-fuseki-1"

# Runs in the app container: argv is the variant, the dataset and the count; the IRIs come on stdin.
CLIENT = r"""
import asyncio, json, statistics, sys, time
from pathlib import Path
import httpx2
import browl.fuseki as f
from browl.annotations import _ANNOTATIONS, _VALUE_ANNOTATIONS
from browl.axioms import _AXIOMS, _AXIOM_ANNOTATIONS, _SYMMETRIC
from browl.precache.core import PREFIXES

variant, dataset, n = sys.argv[1], sys.argv[2], int(sys.argv[3])
iris = sys.stdin.read().split()
TRIVIAL = "SELECT ?x WHERE { } LIMIT 0"
comments = "".join(l + "\n" for l in Path(f.__file__).with_name("sparql").joinpath(
    "entity-value-annotations.rq").read_text().splitlines() if l.startswith("#"))
QUERIES = {
    "entity-value-annotations": ("select", _VALUE_ANNOTATIONS),
    "entity-axiom-annotations": ("construct", _AXIOM_ANNOTATIONS),
    "entity-annotations": ("select", _ANNOTATIONS), "entity-axioms": ("construct", _AXIOMS),
    "entity-symmetric": ("construct", _SYMMETRIC),
}

def requests():
    if variant == "trivial":
        return [("select", TRIVIAL)] * n
    if variant == "trivial+comments":
        return [("select", PREFIXES + comments + TRIVIAL)] * n
    kind, query = QUERIES[variant]
    return [(kind, f.filled_query(query, {"$entity": f"<{iri}>"})) for iri in iris[:n]]

async def main():
    async with httpx2.AsyncClient(base_url="http://fuseki:3030") as http:
        client = f.FusekiClient(http)
        todo = requests()
        for kind, q in todo[:50]:  # warm: connections, JIT, caches
            await getattr(client, kind)(dataset, q)
        times, sizes = [], []
        cpu0 = time.process_time()
        for kind, q in todo:
            t = time.perf_counter()
            r = await getattr(client, kind)(dataset, q)
            times.append((time.perf_counter() - t) * 1000)
            sizes.append(len(r) if isinstance(r, bytes) else len(r.rows))
        cpu = time.process_time() - cpu0
        o = sorted(times)
        print(json.dumps({"requests": len(times), "query_chars": round(statistics.mean(len(q) for _, q in todo)),
            "result_mean": round(statistics.mean(sizes), 1), "ms_p50": round(statistics.median(o), 3),
            "ms_p95": round(o[round(0.95 * (len(o) - 1))], 3), "ms_mean": round(statistics.mean(o), 3),
            "client_cpu_ms": round(1000 * cpu / len(times), 3)}))

asyncio.run(main())
"""


def fuseki_cpu_s() -> float:
    cmd = ["docker", "exec", FUSEKI, "cat", "/sys/fs/cgroup/cpu.stat"]
    stat = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return int(stat.stdout.split()[1]) / 1e6  # usage_usec, the first line


def dataset() -> str:
    """The dataset the app serves, from Fuseki's log of its last request."""
    log = subprocess.run(["docker", "logs", "--tail", "200", FUSEKI], capture_output=True, text=True, check=True).stdout
    return next(line.split("/")[-2] for line in reversed(log.splitlines()) if "/sparql" in line and "POST" in line)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--n", type=int, default=400, help="entities for each real query")
    parser.add_argument("--trivial", type=int, default=2000, help="requests for each trivial variant")
    parser.add_argument("--label", default="")
    args = parser.parse_args()
    name = dataset()
    # The sample's IRIs, skipping its 5 hubs, so the times are an ordinary entity's.
    iris = "\n".join((HERE / "data" / "iris.txt").read_text().split()[5:])
    variants = ["trivial", "trivial+comments", "entity-value-annotations", "entity-axiom-annotations"]
    variants += ["entity-annotations", "entity-axioms", "entity-symmetric"]
    for variant in variants:
        count = args.trivial if variant.startswith("trivial") else args.n
        before = fuseki_cpu_s()
        run = subprocess.run(
            ["docker", "exec", "-i", APP, "python", "-c", CLIENT, variant, name, str(count)],
            input=iris,
            capture_output=True,
            text=True,
            check=True,
        )
        used = fuseki_cpu_s() - before
        result = json.loads(run.stdout)
        # Fuseki's CPU over the variant, warm-up included, per request: the 50 warm-up requests are counted too.
        result["fuseki_cpu_ms"] = round(1000 * used / (result["requests"] + 50), 3)
        line = json.dumps({"label": args.label, "variant": variant} | result)
        print(line, flush=True)
        with open(HERE / "data" / "overhead.jsonl", "a") as f:
            f.write(line + "\n")
        time.sleep(2)


if __name__ == "__main__":
    main()
