"""P-35: the heap a render worker needs, from the inputs pages hand it, measured at decreasing heap sizes.

A render worker runs one render at a time, so its heap is a baseline plus one render's peak, and the peak is bounded by
the largest input it's given. This collects real inputs from a store, makes synthetic ones at browl's limits, then
renders all of them in a fresh JVM at each heap size, as a worker would: the OWLAPI's parse and the conversion to nodes
(`browl.axioms.entity_axioms`, `browl.usage_axioms.usage_axioms`), then the tokens, the line layout, the sort text and
the JSON (`browl.owl`). Each heap size runs in its own process, since the JVM's heap is fixed at start and it exits on
running out (-XX:+ExitOnOutOfMemoryError, exit code 3); a run that runs out goes on from the next input.

Usage, from the repo root, with JAVA_HOME pointing at Java 21:
    poetry run python research/P-35/heap.py collect URL NAME [--top N] [--sample N] [--iri IRI ...]
    poetry run python research/P-35/heap.py sweep URL NAME [--keep N]
    poetry run python research/P-35/heap.py synth [--mb 1 4 16 64]
    poetry run python research/P-35/heap.py measure INPUTS... --heap 512m 256m 128m [--runs N] [--label LABEL]

`collect` reads each sampled entity's Overview fragment (`browl.axioms.fetch_fragment`) and its Usage tab's first page's
fragments (`browl.usage_tab.fetch_usage_fragments`) from a store S-7's Fuseki serves as /gen-1: the `--top` most-used
entities, a random `--sample` of the rest, and any `--iri`. It first builds the derived database and usage table, with
browl's own code, in data/NAME/, unless they're there. It writes data/NAME.pickle. `sweep` records the size of every
entity's Overview fragment and every Usage page's fragments, and keeps the largest as inputs. `synth` writes
data/synthetic.pickle. `measure` writes data/measure-LABEL.json: per heap size, the worker's baseline (heap after a
warm-up and a GC, and resident memory), and per input its peak heap (the sum of the heap pools' peaks, so an upper
bound), render time and GC time.
"""

import argparse
import asyncio
import heapq
import json
import math
import os
import pickle
import random
import re
import resource
import sqlite3
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx2

HERE = Path(__file__).parent
DATA = HERE / "data"
ROBOT_JAR = Path(os.environ.get("ROBOT_JAR") or HERE.parents[1] / ".cache" / "robot.jar")  # the app image sets it
GENERATION = 1
OWL = "http://www.w3.org/2002/07/owl#"
RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
RDFS = "http://www.w3.org/2000/01/rdf-schema#"
SYNTH = "urn:p35:"


# Inputs: each is {"source", "kind" ("overview" or "usage"), "iri", "args", "bytes"}; `args` are the render function's.


def overview_input(source: str, iri: str, ntriples: bytes) -> dict[str, Any]:
    return {"source": source, "kind": "overview", "iri": iri, "args": (ntriples, iri), "bytes": len(ntriples)}


async def collect(url: str, name: str, top: int, sample: int, extra: list[str]) -> None:
    from browl import usage_tab
    from browl.axioms import TooManyAxiomsError, fetch_fragment
    from browl.derived import DerivedReader, derived_path
    from browl.fuseki import FusekiClient
    from browl.jobs import JobContext
    from browl.jobtypes import Reasoner
    from browl.precache.keys import build_keys
    from browl.precache.stage import HOOKS, on_thread, pre_cache
    from browl.precache.usage_table import Progress, fill_usage_table
    from browl.settings import Settings
    from browl.usage_tables import UsageTables, build_file, table_path
    from browl.usages import UsageStore, read_table_page

    data_dir = DATA / name
    settings = Settings.model_validate(
        {"BASE_URL": "http://purl.obolibrary.org/obo/", "AUTH_DISABLED": True, "DATA_DIR": str(data_dir)}
    )
    keys = build_keys(settings, HOOKS)
    dataset = f"gen-{GENERATION}"
    inputs: list[dict[str, Any]] = []
    skipped: list[tuple[str, str, str]] = []
    async with httpx2.AsyncClient(base_url=url, timeout=600) as http:
        sparql = FusekiClient(http)
        if not derived_path(data_dir, GENERATION).exists():
            began = time.perf_counter()
            await pre_cache(JobContext(GENERATION, settings, Reasoner.NONE), http)
            print(f"derived database built in {time.perf_counter() - began:.0f} s", flush=True)
        if not table_path(data_dir, GENERATION).exists():
            began = time.perf_counter()
            async with on_thread(build_file(data_dir, GENERATION, "bench"), "usage-table") as db:
                await fill_usage_table(sparql, dataset, "", db, Progress())
            print(f"usage table built in {time.perf_counter() - began:.0f} s", flush=True)
        with sqlite3.connect(table_path(data_dir, GENERATION)) as table:
            counts = table.execute("SELECT entity FROM usage_count WHERE listed > 0 ORDER BY listed DESC").fetchall()
        with sqlite3.connect(derived_path(data_dir, GENERATION)) as derived:
            everyone = [row[0] for row in derived.execute("SELECT id FROM entity ORDER BY id")]
            picked = [row[0] for row in counts[:top]]
            rest = sorted(set(everyone) - set(picked))
            picked += random.Random(35).sample(rest, min(sample, len(rest)))
            iris = [derived.execute("SELECT iri FROM entity WHERE id = ?", (n,)).fetchone()[0] for n in picked]
        iris = list(dict.fromkeys([*iris, *extra]))
        tables = UsageTables(data_dir, sparql, keys)
        tables.key = "bench"  # as it was built above
        reader = DerivedReader(data_dir, keys)
        store = UsageStore(sparql, reader, GENERATION, "", tables)
        for iri in iris:
            try:
                fragment = await fetch_fragment(sparql, dataset, iri)
                inputs.append(overview_input(name, iri, fragment.ntriples))
            except TooManyAxiomsError as error:
                skipped.append((iri, "overview", str(error)))
            table_page = await read_table_page(store, iri, 0, usage_tab.PAGE_USAGES)
            if table_page is None or not table_page.usages:
                continue
            try:
                fragments = await usage_tab.fetch_usage_fragments(store, iri, table_page.usages)
            except TooManyAxiomsError as error:
                skipped.append((iri, "usage", str(error)))
                continue
            groups = usage_tab._grouped(table_page.usages)
            subjects = {str(subject): len(each) for subject, each in groups if subject is not None}
            args = (
                fragments.subject,
                fragments.general,
                iri,
                subjects,
                fragments.annotations,
                fragments.assertions,
            )
            size = sum(len(part) for part in args if isinstance(part, bytes))
            inputs.append({"source": name, "kind": "usage", "iri": iri, "args": args, "bytes": size})
        reader.close()
        await tables.close()
    DATA.mkdir(exist_ok=True)
    (DATA / f"{name}.pickle").write_bytes(pickle.dumps(inputs))
    sizes = sorted(each["bytes"] for each in inputs)
    print(json.dumps({"inputs": len(inputs), "skipped": skipped, "bytes": summary(sizes)}, indent=1))


async def sweep(url: str, name: str, keep: int) -> None:
    """Fetch every entity's Overview fragment and every page of its Usage tab, recording their sizes.

    Needs the derived database and usage table `collect` built. Writes data/NAME-sweep.json (the sizes' distribution
    per kind, the largest, and what was refused), and data/NAME-largest.pickle: the `keep` largest inputs of each kind,
    for `measure`.
    """
    from browl import usage_tab
    from browl.axioms import TooManyAxiomsError, fetch_fragment
    from browl.derived import DerivedReader, derived_path
    from browl.fuseki import FusekiClient
    from browl.precache.keys import build_keys
    from browl.precache.stage import HOOKS
    from browl.settings import Settings
    from browl.usage_tables import UsageTables, table_path
    from browl.usages import UsageStore, read_table_page

    data_dir = DATA / name
    settings = Settings.model_validate(
        {"BASE_URL": "http://purl.obolibrary.org/obo/", "AUTH_DISABLED": True, "DATA_DIR": str(data_dir)}
    )
    keys = build_keys(settings, HOOKS)
    dataset = f"gen-{GENERATION}"
    with sqlite3.connect(derived_path(data_dir, GENERATION)) as derived:
        ids = dict(derived.execute("SELECT id, iri FROM entity"))
    with sqlite3.connect(table_path(data_dir, GENERATION)) as table:
        listed = table.execute("SELECT entity, listed FROM usage_count WHERE listed > 0").fetchall()
    iris = sorted(set(ids.values()))
    sizes: dict[str, list[int]] = {"overview": [], "usage": []}
    largest: dict[str, list[tuple[int, int, dict[str, Any]]]] = {"overview": [], "usage": []}
    refused: list[tuple[str, str, int, str]] = []
    began = time.monotonic()

    def record(kind: str, each: dict[str, Any]) -> None:
        sizes[kind].append(each["bytes"])
        heap = largest[kind]
        item = (each["bytes"], len(sizes[kind]), each)  # the count breaks ties, so dicts are never compared
        if len(heap) < keep:
            heapq.heappush(heap, item)
        elif item > heap[0]:
            heapq.heapreplace(heap, item)

    def progress(done: int, total: int, what: str) -> None:
        if done % 2000 == 0:
            print(f"{what}: {done:,} of {total:,} after {time.monotonic() - began:.0f} s", flush=True)

    async with httpx2.AsyncClient(base_url=url, timeout=600) as http:
        sparql = FusekiClient(http)
        for done, iri_ in enumerate(iris):
            progress(done, len(iris), "overviews")
            try:
                fragment = await fetch_fragment(sparql, dataset, iri_)
            except TooManyAxiomsError as error:
                refused.append((iri_, "overview", 1, str(error)))
                continue
            record("overview", overview_input(name, iri_, fragment.ntriples))
        tables = UsageTables(data_dir, sparql, keys)
        tables.key = "bench"  # as `collect` built it
        reader = DerivedReader(data_dir, keys)
        store = UsageStore(sparql, reader, GENERATION, "", tables)
        pages = [
            (ids[entity], page) for entity, count in listed for page in range(math.ceil(count / usage_tab.PAGE_USAGES))
        ]
        for done, (iri_, page) in enumerate(pages):
            progress(done, len(pages), "usage pages")
            first = page * usage_tab.PAGE_USAGES
            table_page = await read_table_page(store, iri_, first, first + usage_tab.PAGE_USAGES)
            if table_page is None or not table_page.usages:
                continue
            try:
                fragments = await usage_tab.fetch_usage_fragments(store, iri_, table_page.usages)
            except TooManyAxiomsError as error:
                refused.append((iri_, "usage", page + 1, str(error)))
                continue
            groups = usage_tab._grouped(table_page.usages)
            subjects = {str(subject): len(each) for subject, each in groups if subject is not None}
            args = (fragments.subject, fragments.general, iri_, subjects, fragments.annotations, fragments.assertions)
            size = sum(len(part) for part in args if isinstance(part, bytes))
            record(
                "usage", {"source": name, "kind": "usage", "iri": iri_, "page": page + 1, "args": args, "bytes": size}
            )
        reader.close()
        await tables.close()
    kept = [each for kind in largest for _, _, each in sorted(largest[kind], key=lambda item: -item[0])]
    DATA.mkdir(exist_ok=True)
    (DATA / f"{name}-largest.pickle").write_bytes(pickle.dumps(kept))
    result = {
        "seconds": round(time.monotonic() - began),
        "refused": refused,
        **{
            kind: {
                "inputs": len(values),
                "bytes": summary(values) | {"p99": sorted(values)[math.ceil(0.99 * len(values)) - 1]},
                "over_1MB": sum(value > 2**20 for value in values),
                "largest": [
                    {"iri": each["iri"], "page": each.get("page"), "bytes": each["bytes"]}
                    for each in kept
                    if each["kind"] == kind
                ][:10],
            }
            for kind, values in sizes.items()
        },
    }
    (DATA / f"{name}-sweep.json").write_text(json.dumps(result, indent=1))
    print(json.dumps(result, indent=1))


def triple(s: str, p: str, o: str) -> str:
    return f"{s} {p} {o} .\n"


def iri(value: str) -> str:
    return f"<{value}>"


def declared(iris: list[str], kind: str = "Class") -> list[str]:
    return [triple(iri(each), iri(RDF + "type"), iri(OWL + kind)) for each in iris]


def synthetic(megabytes: list[int]) -> list[dict[str, Any]]:
    """Fragments for one entity, E, at browl's limits (`browl.axioms`, `browl.nesting`), as `fetch_fragment` returns."""
    from browl.axioms import MAX_AXIOMS, MAX_FRAGMENT_ANNOTATIONS, MAX_FRAGMENT_IRIS
    from browl.nesting import MAX_DEPTH

    entity, p = SYNTH + "E", SYNTH + "p"
    cases: dict[str, list[str]] = {}
    # One SubClassOf axiom with annotations of large literals, as many as fit under MAX_FRAGMENT_ANNOTATIONS.
    for mb in megabytes:
        count = min(MAX_FRAGMENT_ANNOTATIONS - 1, max(1, mb * 16))
        size = mb * 2**20 // count
        lines = declared([entity, SYNTH + "C"])
        axiom = "_:ax"
        lines += [
            triple(iri(entity), iri(RDFS + "subClassOf"), iri(SYNTH + "C")),
            triple(axiom, iri(RDF + "type"), iri(OWL + "Axiom")),
            triple(axiom, iri(OWL + "annotatedSource"), iri(entity)),
            triple(axiom, iri(OWL + "annotatedProperty"), iri(RDFS + "subClassOf")),
            triple(axiom, iri(OWL + "annotatedTarget"), iri(SYNTH + "C")),
        ]
        lines += [triple(axiom, iri(RDFS + "comment"), f'"{n} {"x" * size}"') for n in range(count)]
        cases[f"literals-{mb}MB"] = lines
    # One SubClassOf a union of as many classes as MAX_FRAGMENT_IRIS allows.
    members = [f"{SYNTH}U{n}" for n in range(MAX_FRAGMENT_IRIS - 10)]
    lines = declared([entity, *members])
    lines += [
        triple(iri(entity), iri(RDFS + "subClassOf"), "_:u"),
        triple("_:u", iri(RDF + "type"), iri(OWL + "Class")),
        triple("_:u", iri(OWL + "unionOf"), "_:l0"),
    ]
    for n, member in enumerate(members):
        rest = f"_:l{n + 1}" if n + 1 < len(members) else iri(RDF + "nil")
        lines += [triple(f"_:l{n}", iri(RDF + "first"), iri(member)), triple(f"_:l{n}", iri(RDF + "rest"), rest)]
    cases[f"union-{len(members)}-iris"] = lines
    # MAX_AXIOMS SubClassOf axioms, each `p some (A and B)`.
    lines = declared([entity])
    lines += declared([p], "ObjectProperty")
    for n in range(MAX_AXIOMS):
        a, b = f"{SYNTH}A{n}", f"{SYNTH}B{n}"
        lines += declared([a, b])
        lines += [
            triple(iri(entity), iri(RDFS + "subClassOf"), f"_:r{n}"),
            triple(f"_:r{n}", iri(RDF + "type"), iri(OWL + "Restriction")),
            triple(f"_:r{n}", iri(OWL + "onProperty"), iri(p)),
            triple(f"_:r{n}", iri(OWL + "someValuesFrom"), f"_:i{n}"),
            triple(f"_:i{n}", iri(RDF + "type"), iri(OWL + "Class")),
            triple(f"_:i{n}", iri(OWL + "intersectionOf"), f"_:i{n}a"),
            triple(f"_:i{n}a", iri(RDF + "first"), iri(a)),
            triple(f"_:i{n}a", iri(RDF + "rest"), f"_:i{n}b"),
            triple(f"_:i{n}b", iri(RDF + "first"), iri(b)),
            triple(f"_:i{n}b", iri(RDF + "rest"), iri(RDF + "nil")),
        ]
    cases[f"axioms-{MAX_AXIOMS}"] = lines
    # SubClassOf `p some (p some (… C))`, as deep as MAX_DEPTH allows (the axiom is depth 1).
    depth = MAX_DEPTH - 1
    lines = declared([entity, SYNTH + "C"])
    lines += declared([p], "ObjectProperty")
    lines.append(triple(iri(entity), iri(RDFS + "subClassOf"), "_:d0"))
    for n in range(depth - 1):
        filler = f"_:d{n + 1}" if n + 2 < depth else iri(SYNTH + "C")
        lines += [
            triple(f"_:d{n}", iri(RDF + "type"), iri(OWL + "Restriction")),
            triple(f"_:d{n}", iri(OWL + "onProperty"), iri(p)),
            triple(f"_:d{n}", iri(OWL + "someValuesFrom"), filler),
        ]
    cases[f"depth-{depth}"] = lines
    return [
        overview_input("synthetic", entity, "".join(lines).encode()) | {"case": case} for case, lines in cases.items()
    ]


def label(each: dict[str, Any]) -> str:
    return each.get("case") or f"{each['source']} {each['kind']} {each['iri']}"


# The worker's work, in a child process with its own JVM.


def child(heap: str, runs: int, start: int, paths: list[str]) -> None:
    import jpype

    from browl import owl, render_worker
    from browl.axioms import entity_axioms
    from browl.usage_axioms import usage_axioms

    before_jvm = rss_mb()  # Python with browl's modules imported
    render_worker.start_java(str(ROBOT_JAR), [f"-Xmx{heap}", "-XX:+ExitOnOutOfMemoryError", "-Xrs"])
    adapter: Any = None

    def beans() -> tuple[Any, list[Any], list[Any]]:
        factory = jpype.JClass("java.lang.management.ManagementFactory")
        heap_type = jpype.JClass("java.lang.management.MemoryType").HEAP
        pools = [pool for pool in factory.getMemoryPoolMXBeans() if pool.getType() == heap_type]
        return factory.getMemoryMXBean(), pools, list(factory.getGarbageCollectorMXBeans())

    def render(each: dict[str, Any]) -> int:
        """Do a worker's work for one input; return how many axioms it gave."""
        nonlocal adapter
        if each["kind"] == "overview":
            found = entity_axioms(*each["args"])
        else:
            by_subject, general = usage_axioms(*each["args"])
            found = [axiom for axioms in by_subject.values() for axiom in axioms] + general
        for axiom in found:
            tokens = axiom.manchester_tokens()
            owl.manchester_lines(tokens)
            owl.manchester_text(tokens)
        if adapter is None:
            from pydantic import TypeAdapter

            adapter = TypeAdapter(list[owl.AnyAxiom])
        adapter.dump_json(found)
        return len(found)

    def measure(each: dict[str, Any]) -> dict[str, Any]:
        memory, pools, collectors = beans()
        times, peaks, gc_ms, axioms = [], [], [], 0
        for _ in range(runs + 1):  # the first run warms up
            for pool in pools:
                pool.resetPeakUsage()
            gc_before = sum(int(c.getCollectionTime()) for c in collectors)
            began = time.perf_counter()
            axioms = render(each)
            times.append((time.perf_counter() - began) * 1000)
            gc_ms.append(sum(int(c.getCollectionTime()) for c in collectors) - gc_before)
            peaks.append(sum(int(pool.getPeakUsage().getUsed()) for pool in pools) / 2**20)
        return {
            "axioms": axioms,
            "ms": round(statistics.median(times[1:]), 1),
            "gc_ms": max(gc_ms[1:]),
            "peak_mb": round(max(peaks), 1),
            "committed_mb": round(int(memory.getHeapMemoryUsage().getCommitted()) / 2**20, 1),
            "non_heap_mb": round(int(memory.getNonHeapMemoryUsage().getUsed()) / 2**20, 1),
        }

    def baseline() -> dict[str, Any]:
        memory, _, _ = beans()
        lines = [
            *declared([SYNTH + "E", SYNTH + "C"]),
            triple(iri(SYNTH + "E"), iri(RDFS + "subClassOf"), iri(SYNTH + "C")),
        ]
        warm = overview_input("warm-up", SYNTH + "E", "".join(lines).encode())
        for _ in range(20):
            render(warm)
        system = jpype.JClass("java.lang.System")
        for _ in range(3):
            system.gc()
        return {"heap_used_mb": round(int(memory.getHeapMemoryUsage().getUsed()) / 2**20, 1)}

    def run(job: Any) -> Any:
        return job()  # on the main thread, which started the JVM, as in a render worker

    print(json.dumps({"baseline": run(baseline) | {"rss_before_jvm_mb": before_jvm, "rss_mb": rss_mb()}}), flush=True)
    inputs = [each for path in paths for each in pickle.loads(Path(path).read_bytes())]
    for index in range(start, len(inputs)):
        each = inputs[index]
        print(json.dumps({"start": index}), flush=True)
        result = run(lambda each=each: measure(each))
        print(json.dumps({"index": index, **result, "rss_mb": rss_mb()}), flush=True)
    print(json.dumps({"peak_rss_mb": peak_rss_mb(), "rss_mb": rss_mb()}), flush=True)


def rss_mb() -> float:
    status = Path("/proc/self/status")
    if status.exists():  # Linux, whose slim images have no `ps`
        return round(int(re.search(r"^VmRSS:\s+(\d+) kB", status.read_text(), re.MULTILINE)[1]) / 1024, 1)  # type: ignore[index]
    out = subprocess.run(["ps", "-o", "rss=", "-p", str(os.getpid())], check=True, capture_output=True, text=True)
    return round(int(out.stdout.strip()) / 1024, 1)


def peak_rss_mb() -> float:
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(peak / 2**20 if sys.platform == "darwin" else peak / 1024, 1)


# The parent: one child per heap size, going on past each input that runs it out of heap.


def heap_bytes(heap: str) -> int:
    number, unit = re.fullmatch(r"(\d+)([kmg]?)", heap.lower()).groups()  # type: ignore[union-attr]
    return int(number) * 1024 ** " kmg".index(unit or " ")


def measure(paths: list[str], heaps: list[str], runs: int, timeout: float, name: str) -> None:
    inputs = [each for path in paths for each in pickle.loads(Path(path).read_bytes())]
    labels = [label(each) for each in inputs]
    results: dict[str, Any] = {
        "inputs": [{"label": la, "bytes": e["bytes"]} for la, e in zip(labels, inputs, strict=True)]
    }
    for heap in sorted(heaps, key=heap_bytes, reverse=True):
        rows: dict[int, dict[str, Any]] = {}
        failed: list[dict[str, Any]] = []
        baseline: dict[str, Any] = {}
        end: dict[str, Any] = {}
        start = 0
        while start < len(inputs):
            command = [sys.executable, __file__, "child", heap, str(runs), str(start), *paths]
            current, code = None, None
            began = time.monotonic()
            with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True) as process:
                assert process.stdout
                for line in process.stdout:
                    if not line.startswith("{"):  # the JVM's own messages, such as on running out of heap
                        continue
                    message = json.loads(line)
                    if "baseline" in message:
                        baseline = baseline or message["baseline"]
                    elif "start" in message:
                        current = message["start"]
                    elif "index" in message:
                        rows[message.pop("index")] = message
                        current = None
                    else:
                        end = message
                    if time.monotonic() - began > timeout:
                        process.kill()
                        code = "timeout"
                        break
                code = code or process.wait()
            if current is None:
                break
            failed.append({"label": labels[current], "bytes": inputs[current]["bytes"], "exit": code})
            print(json.dumps({"heap": heap, "failed": failed[-1]}), flush=True)
            start = current + 1
        real = [rows[i] for i in rows if "case" not in inputs[i]]
        result = {
            "baseline": baseline,
            "end": end,
            "rendered": len(rows),
            "failed": failed,
            "peak_mb": summary([row["peak_mb"] for row in real]),
            "real_ms": summary([row["ms"] for row in real]),
            "real_gc_ms": summary([row["gc_ms"] for row in real]),
            "real_rss_mb": max((row["rss_mb"] for row in real), default=None),
            "largest_peaks": sorted(
                ({"label": labels[i], "bytes": inputs[i]["bytes"]} | row for i, row in rows.items()),
                key=lambda row: -row["peak_mb"],
            )[:8],
            "synthetic": {labels[i]: row for i, row in rows.items() if "case" in inputs[i]},
        }
        results[heap] = result
        print(json.dumps({"heap": heap} | {k: v for k, v in result.items() if k != "largest_peaks"}), flush=True)
    DATA.mkdir(exist_ok=True)
    (DATA / f"measure-{name}.json").write_text(json.dumps(results, indent=1))


def summary(values: list[float]) -> dict[str, float]:
    if not values:
        return {}
    ordered = sorted(values)
    p95 = ordered[min(len(ordered) - 1, math.ceil(0.95 * len(ordered)) - 1)]
    return {"p50": round(statistics.median(ordered), 1), "p95": round(p95, 1), "max": round(ordered[-1], 1)}


def main() -> None:
    if sys.argv[1] == "child":
        heap, runs, start, *paths = sys.argv[2:]
        child(heap, int(runs), int(start), paths)
        return
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    collecting = commands.add_parser("collect")
    collecting.add_argument("url")
    collecting.add_argument("name")
    collecting.add_argument("--top", type=int, default=30)
    collecting.add_argument("--sample", type=int, default=300)
    collecting.add_argument("--iri", action="append", default=[])
    sweeping = commands.add_parser("sweep")
    sweeping.add_argument("url")
    sweeping.add_argument("name")
    sweeping.add_argument("--keep", type=int, default=20)
    making = commands.add_parser("synth")
    making.add_argument("--mb", type=int, nargs="+", default=[1, 4, 16, 64])
    measuring = commands.add_parser("measure")
    measuring.add_argument("inputs", nargs="+")
    measuring.add_argument("--heap", nargs="+", required=True)
    measuring.add_argument("--runs", type=int, default=3)
    measuring.add_argument("--timeout", type=float, default=1800, help="seconds per child process")
    measuring.add_argument("--label", default="run")
    args = parser.parse_args()
    if args.command == "collect":
        asyncio.run(collect(args.url, args.name, args.top, args.sample, args.iri))
    elif args.command == "sweep":
        asyncio.run(sweep(args.url, args.name, args.keep))
    elif args.command == "synth":
        made = synthetic(args.mb)
        DATA.mkdir(exist_ok=True)
        (DATA / "synthetic.pickle").write_bytes(pickle.dumps(made))
        print(json.dumps({label(each): each["bytes"] for each in made}, indent=1))
    else:
        measure(args.inputs, args.heap, args.runs, args.timeout, args.label)


if __name__ == "__main__":
    main()
