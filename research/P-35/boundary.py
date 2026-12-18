"""P-35: what crossing the process boundary costs a panel, rendered by a render worker rather than in the web process.

For each input that `heap.py collect` or `synth` saved, it times the render three ways, each the median of `--runs`
runs after one to warm up:

- `direct_ms`: the worker's work done in this process (`browl.render_worker.handle`), as the web process did it before
  P-35: the OWLAPI's parse and the conversion to nodes, and nothing else.
- `pool_ms`: the panel's whole call through a `browl.render.RenderPool` of one worker: the request's JSON, the pipe
  both ways, the worker's work and its reply's JSON, the reply validated into the nodes, and the worker's RSS read.
- `web_ms`: of that, the web process's own CPU work, which holds its event loop: the request's JSON and the reply's
  validation.

It also records each reply's size against its input's, for the reply's cap (`browl.render.REPLY_SIZE_FACTOR`), and the
time to replace a worker: from killing it until its replacement is ready.

Usage, in the app's image (see README.md):
    python research/P-35/boundary.py data/uberon.pickle data/hpo.pickle data/synthetic.pickle [--runs 5]
"""

import argparse
import asyncio
import json
import os
import pickle
import statistics
import time
from pathlib import Path
from typing import Any

from browl import render_worker
from browl.axioms import TooManyAxiomsError
from browl.enums import RenderPanel
from browl.owlapi import FragmentError
from browl.render import FailureKey, RenderError, RenderPool, process_rss
from browl.render_worker import REPLY, REQUEST, OverviewRequest, UsageRequest

HERE = Path(__file__).parent
DATA = HERE / "data"
MAX_BYTES = 4_000_000  # RENDER_MAX_BYTES' default
ROBOT_JAR = Path(os.environ.get("ROBOT_JAR") or HERE.parents[1] / ".cache" / "robot.jar")


def request_of(each: dict[str, Any]) -> OverviewRequest | UsageRequest:
    if each["kind"] == "overview":
        ntriples, iri = each["args"]
        return OverviewRequest(ntriples=ntriples.decode(), iri=iri)
    subject, general, iri, subjects, annotations, assertions = each["args"]
    return UsageRequest(
        subject=subject.decode(),
        general=general.decode(),
        iri=iri,
        subjects=subjects,
        annotations=annotations.decode(),
        assertions=assertions.decode(),
    )


async def through_pool(pool: RenderPool, each: dict[str, Any], key: FailureKey) -> None:
    if each["kind"] == "overview":
        await pool.entity_axioms(key, *each["args"])
    else:
        await pool.usage_axioms(key._replace(panel=RenderPanel.USAGE), *each["args"])


def median_ms(times: list[float]) -> float:
    return round(statistics.median(times) * 1000, 2)


async def measure(paths: list[str], runs: int) -> dict[str, Any]:
    inputs = [each for path in paths for each in pickle.loads(Path(path).read_bytes())]
    inputs = [each for each in inputs if each["bytes"] <= MAX_BYTES]  # a larger one never reaches a worker
    render_worker.start_java(str(ROBOT_JAR), ["-Xmx64m", "-XX:+UseSerialGC", "-XX:TieredStopAtLevel=1", "-Xrs"])
    pool = RenderPool(ROBOT_JAR, 1, "64m", 2**40, 30.0, 30.0, 4_000_000)  # RSS checked, never replaced
    await pool.start()
    results = []
    try:
        for index, each in enumerate(inputs):
            request = request_of(each)
            key = FailureKey(1, f"{each['iri']}#{index}", RenderPanel.OVERVIEW)
            direct, through, web = [], [], []
            reply_bytes = 0
            for run in range(runs + 1):
                began = time.perf_counter()
                reply = render_worker.handle(request)
                direct.append(time.perf_counter() - began)
                payload = REPLY.dump_json(reply)
                reply_bytes = len(payload)
                began = time.perf_counter()
                REQUEST.dump_json(request)
                REPLY.validate_json(payload)
                web.append(time.perf_counter() - began)
                began = time.perf_counter()
                try:
                    await through_pool(pool, each, key)
                except (TooManyAxiomsError, FragmentError, RenderError) as error:  # as the web process sees them
                    if run == 0:
                        print(f"{each['iri']}: {type(error).__name__}: {error}", flush=True)
                through.append(time.perf_counter() - began)
            results.append(
                {
                    "source": each["source"],
                    "kind": each["kind"],
                    "iri": each["iri"],
                    "bytes": each["bytes"],
                    "reply_bytes": reply_bytes,
                    "direct_ms": median_ms(direct[1:]),
                    "pool_ms": median_ms(through[1:]),
                    "web_ms": median_ms(web[1:]),
                }
            )
        replacements = []
        for _ in range(5):
            worker = pool._free.get_nowait()  # as `call` takes it
            began = time.perf_counter()
            pool._replace(worker)
            while pool._free.empty():
                await asyncio.sleep(0.005)
            replacements.append(time.perf_counter() - began)
        [worker] = pool._workers
        rss = await process_rss(worker.process.pid)
    finally:
        await pool.close()
    return {"inputs": results, "replace_s": [round(each, 2) for each in replacements], "rss_mb": (rss or 0) >> 20}


def summarize(report: dict[str, Any]) -> None:
    def quantiles(values: list[float]) -> str:
        values = sorted(values)
        p50, p95 = values[len(values) // 2], values[min(len(values) - 1, int(len(values) * 0.95))]
        return f"{p50:.2f} / {p95:.2f} / {values[-1]:.2f}"

    groups: dict[str, list[dict[str, Any]]] = {}
    for each in report["inputs"]:
        groups.setdefault("synthetic" if each["source"] == "synthetic" else "real", []).append(each)
    for name, rows in groups.items():
        print(f"{name}: {len(rows)} inputs; ms p50 / p95 / max")
        print("  direct", quantiles([row["direct_ms"] for row in rows]))
        print("  pool  ", quantiles([row["pool_ms"] for row in rows]))
        print("  added ", quantiles([row["pool_ms"] - row["direct_ms"] for row in rows]))
        print("  web   ", quantiles([row["web_ms"] for row in rows]))
        print("  reply / input bytes", quantiles([row["reply_bytes"] / max(1, row["bytes"]) for row in rows]))
        if name == "synthetic":
            for row in rows:
                print(
                    f"    {row['iri']}: {row['bytes']:,} B → reply {row['reply_bytes']:,} B,"
                    f" direct {row['direct_ms']} ms, pool {row['pool_ms']} ms, web {row['web_ms']} ms"
                )
    print("replace s", report["replace_s"], "rss MB", report["rss_mb"])


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("paths", nargs="+")
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--label", default="boundary")
    args = parser.parse_args()
    report = asyncio.run(measure(args.paths, args.runs))
    (DATA / f"{args.label}.json").write_text(json.dumps(report, indent=1))
    summarize(report)


if __name__ == "__main__":
    main()
