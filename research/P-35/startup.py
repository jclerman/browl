"""P-35: what starting a render worker costs, from its process's start until it's ready for its first page.

A worker is ready once it has imported its modules, started its JVM and rendered once to warm up. Each run starts a
fresh process, as replacing a worker does, and records its wall time and CPU time (all threads: Python's and the JVM's)
to ready, the three steps' wall times, and its resident memory (RSS) when ready. Set the JVM's options as a worker's
with JAVA_TOOL_OPTIONS.

Usage, in the app's image (see README.md):
    python research/P-35/startup.py [--runs N] [--heap 64m]
"""

import argparse
import json
import os
import re
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).parent
ROBOT_JAR = Path(os.environ.get("ROBOT_JAR") or HERE.parents[1] / ".cache" / "robot.jar")  # the app image sets it
NS = "urn:p35:"


def rss_mb() -> float:
    status = Path("/proc/self/status").read_text()
    return round(int(re.search(r"^VmRSS:\s+(\d+) kB", status, re.MULTILINE)[1]) / 1024, 1)  # type: ignore[index]


def child(heap: str) -> None:
    began = time.perf_counter()
    import asyncio

    from pydantic import TypeAdapter

    from browl import owl, owlapi
    from browl.axioms import entity_axioms
    from browl.usage_axioms import usage_axioms  # noqa: F401  (a worker imports it too)

    imported = time.perf_counter()
    owlapi.start_jvm(ROBOT_JAR, heap)
    started = time.perf_counter()

    def warm_up() -> None:
        lines = [
            f"<{NS}{name}> <http://www.w3.org/1999/02/22-rdf-syntax-ns#type> <http://www.w3.org/2002/07/owl#Class> .\n"
            for name in "EC"
        ]
        lines.append(f"<{NS}E> <http://www.w3.org/2000/01/rdf-schema#subClassOf> <{NS}C> .\n")
        found = entity_axioms("".join(lines).encode(), f"{NS}E")
        for axiom in found:
            tokens = axiom.manchester_tokens()
            owl.manchester_lines(tokens)
            owl.manchester_text(tokens)
        TypeAdapter(list[owl.AnyAxiom]).dump_json(found)

    asyncio.run(owlapi.run_java(warm_up))
    ready = time.perf_counter()
    report = {
        "cpu_s": round(time.process_time(), 2),
        "imports_s": round(imported - began, 2),
        "jvm_s": round(started - imported, 2),
        "warm_up_s": round(ready - started, 2),
        "rss_mb": rss_mb(),
    }
    print(json.dumps(report), flush=True)
    sys.stdin.read()  # stay up, as a worker does, until the parent has read the report


def run(heap: str) -> dict[str, Any]:
    began = time.perf_counter()
    process = subprocess.Popen(
        [sys.executable, __file__, "child", heap], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )
    assert process.stdout is not None and process.stdin is not None
    report = json.loads(process.stdout.readline())
    report["wall_s"] = round(time.perf_counter() - began, 2)
    process.stdin.close()
    process.wait()
    return report


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=int, default=7)
    parser.add_argument("--heap", default="64m")
    args, rest = parser.parse_known_args()
    if rest[:1] == ["child"]:
        child(rest[1])
        return
    reports = [run(args.heap) for _ in range(args.runs)]
    for report in reports:
        print(json.dumps(report))
    print("JAVA_TOOL_OPTIONS:", os.environ.get("JAVA_TOOL_OPTIONS"), "heap:", args.heap)
    for key in ("wall_s", "cpu_s", "imports_s", "jvm_s", "warm_up_s", "rss_mb"):
        values = [report[key] for report in reports]
        print(f"{key}: median {statistics.median(values)}, range {min(values)}–{max(values)}")


if __name__ == "__main__":
    main()
