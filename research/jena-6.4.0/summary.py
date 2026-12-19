"""Summarize the comparison's data as Markdown tables (README): loads, load steps, page throughput, memory.

- Loads (`data/loads.jsonl`, `data/load.mem.tsv`): each load's stage times, upload to ready and to the usage table,
  the store's size, and each container's peak anon memory (cgroup) while it ran.
- Load steps (`data/load.steps.jsonl`): each step's time, from the job's progress records (jobwatch.py): a step runs
  from its first record to the next step's. browl records progress at most every 2 s, so a step under 2 s may not
  appear, and its time is counted in the step before.
- Pages (`data/pages.jsonl`, `data/pages.mem.tsv`, `data/pages.host.tsv`): per ontology, version and client count, the
  median of the repeats and their range, with each point's mean CPU of app and Fuseki and Fuseki's peak anon memory
  over the point's measured window; and per run, the System.gc() calls and host load average.

- Fuseki's memory (S-6's run.sh outputs in `data/s6/`): per run, cgroup anon (median / max) idle, under 1- and
  16-client load and during the bulk queries; direct pages/s; bulk times; GC pauses by kind from the GC log (young,
  mixed, full and `System.gc()`), the largest heap left after a pause, and NMT's committed heap after the bulk queries.
- Bulk queries alone (`data/bulk/runs.jsonl`, bulk.sh): per run, the heap, whether both queries completed, their times,
  GC pauses by kind, the largest heap after a pause and the peak anon memory.

Labels are `<onto>-<version>-<run>`, e.g. `ub-62-r1`. Usage: python3 research/jena-6.4.0/summary.py
"""

import gzip
import itertools
import json
import re
import statistics
from collections import defaultdict
from pathlib import Path

DATA = Path(__file__).parent / "data"
MIB = 2**20
ONTO = {"ub": "Uberon", "nc": "NCBITaxon"}
VERSION = {"62": "6.2.0", "64": "6.4.0", "64j25": "6.4.0, Fuseki on Java 25"}


def parts(label: str) -> tuple[str, str, str]:
    onto, version, run = label.split("-", 2)
    return onto, version, run


def jsonl(name: str) -> list[dict]:
    path = DATA / name
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()] if path.exists() else []


def mem_samples(name: str) -> list[tuple[float, str, str, float, int]]:
    """time, phase, container, CPU %, anon bytes."""
    out = []
    path = DATA / name
    if not path.exists():
        return out
    for line in path.read_text().splitlines():
        f = line.split("\t")
        if len(f) >= 7 and f[4]:
            out.append((float(f[0]), f[1], f[2].removesuffix("-1"), float(f[3]), int(f[4])))
    return out


def spread(values: list[float], fmt: str = "{:.1f}") -> str:
    if len(values) == 1:
        return fmt.format(values[0])
    return f"{fmt.format(statistics.median(values))} [{fmt.format(min(values))}–{fmt.format(max(values))}]"


def loads() -> None:
    samples = mem_samples("load.mem.tsv")
    print("### Loads\n")
    print(
        "| load | uploading | imports | loading | pre-caching | upload → ready | → usage table | store MB "
        "| peak anon MiB: app / sandbox / Fuseki | System.gc() | host load before |"
    )
    print("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for d in sorted(jsonl("loads.jsonl"), key=lambda d: (d["label"][:2], d["start"])):
        s = d["stage_seconds"]
        peak = defaultdict(int)
        for _t, phase, c, _cpu, anon in samples:
            if phase == f"load:{d['label']}":
                peak[c] = max(peak[c], anon)
        mem = " / ".join(f"{peak[c] / MIB:,.0f}" if c in peak else "—" for c in ("app", "sandbox", "fuseki"))
        print(
            f"| {d['label']} | {s['uploading']:.1f} | {s['imports']:.1f} | {s['loading']:.1f} | {s['pre-caching']:.1f} "
            f"| {d['upload_to_ready_s']:.1f} | {d['upload_to_usage_table_s']:.1f} | {d['store'].split()[0]} | {mem} "
            f"| {d['fuseki_system_gc']} | {d['loadavg_before'].strip('{} ').split()[0]} |"
        )
    print()


def step_key(r: dict) -> str:
    detail = r["detail"] or ""
    if r["stage"] == "ready":
        return "usage table (background, after ready)"
    if m := re.match(r"Hook \d+ of \d+, (\w+)", detail):
        return f"pre-caching: {m[1]}"
    detail = re.sub(r" · .*", "", detail)
    detail = re.sub(r"\d[\d,]*", "N", detail)
    return f"{r['stage']}: {detail}" if detail else r["stage"]


def steps() -> None:
    by_label: dict[str, list[dict]] = defaultdict(list)
    for r in jsonl("load.steps.jsonl"):
        by_label[r["label"]].append(r)
    times: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))  # onto-version → step → s
    order: dict[str, list[str]] = defaultdict(list)
    for label, rows in by_label.items():
        onto, version, _ = parts(label)
        seq: list[tuple[str, float]] = []
        for r in rows:
            k = step_key(r)
            if not seq or seq[-1][0] != k:
                seq.append((k, r["t"]))
        per: dict[str, float] = defaultdict(float)
        for (k, t), (_, t_next) in itertools.pairwise(seq):
            per[k] += t_next - t
        for k, s in per.items():
            times[onto + version][k].append(s)
            if k not in order[onto]:
                order[onto].append(k)
    for onto in ("ub", "nc"):
        if onto not in order:
            continue
        print(f"### Load steps, {ONTO[onto]}\n")
        print("Seconds; the median of the loads and their range (2 s resolution).\n")
        print("| step | 6.2.0 | 6.4.0 |")
        print("| --- | --- | --- |")
        for k in order[onto]:
            cells = [spread(times[onto + v][k]) if times[onto + v].get(k) else "—" for v in ("62", "64")]
            print(f"| {k.replace('|', '/')} | {' | '.join(cells)} |")
        print()


def pages() -> None:
    samples = mem_samples("pages.mem.tsv")
    points: dict[tuple, list[dict]] = defaultdict(list)
    for d in jsonl("pages.jsonl"):
        onto, version, run = parts(d["label"])
        if run.startswith("quick") or run.endswith("warmup"):
            continue
        window = [s for s in samples if s[1] == f"pages:{d['label']}" and d["start"] <= s[0] <= d["end"]]
        d["fuseki_cpu"] = statistics.fmean([s[3] for s in window if s[2] == "fuseki"] or [0])
        d["app_cpu"] = statistics.fmean([s[3] for s in window if s[2] == "app"] or [0])
        d["fuseki_anon"] = max([s[4] for s in window if s[2] == "fuseki"] or [0]) / MIB
        points[onto, d["ranking"], d["clients"], version].append(d)
    for onto in ("ub", "nc"):
        keys = sorted({k[1:3] for k in points if k[0] == onto})
        if not keys:
            continue
        print(f"### Pages, {ONTO[onto]}\n")
        print(
            "| ranking | clients | version | runs | pages/s | p50 ms | p95 ms | p99 ms | app CPU % | Fuseki CPU % "
            "| Fuseki peak anon MiB | errors |"
        )
        print("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
        for ranking, clients in keys:
            for v, name in VERSION.items():
                ds = points.get((onto, ranking, clients, v))
                if not ds:
                    continue
                print(
                    f"| {ranking} | {clients} | {name} | {len(ds)} | {spread([d['pages_per_s'] for d in ds])} "
                    f"| {spread([d['ms']['p50'] for d in ds])} | {spread([d['ms']['p95'] for d in ds])} "
                    f"| {spread([d['ms']['p99'] for d in ds])} | {spread([d['app_cpu'] for d in ds], '{:.0f}')} "
                    f"| {spread([d['fuseki_cpu'] for d in ds], '{:.0f}')} "
                    f"| {spread([d['fuseki_anon'] for d in ds], '{:,.0f}')} | {sum(d['errors'] for d in ds)} |"
                )
        print()
    host = defaultdict(dict)
    path = DATA / "pages.host.tsv"
    for line in path.read_text().splitlines() if path.exists() else []:
        _t, label, when, loadavg, gcs = line.split("\t")
        host[label][when] = (loadavg.strip("{} ").split()[0], int(gcs or 0))
    print("### Page runs: host load average and Fuseki's System.gc() calls\n")
    print("| run | host load before / after | System.gc() during the run |")
    print("| --- | --- | --- |")
    for label, h in host.items():
        if label.endswith("warmup"):
            continue
        if "before" in h and "after" in h:
            print(f"| {label} | {h['before'][0]} / {h['after'][0]} | {h['after'][1] - h['before'][1]} |")
    print()


def gc_log(root: Path, label: str) -> str:
    """The run's GC log: S-6's run.sh writes `<label>.gc.log`; the committed copy is gzipped."""
    if (root / f"{label}.gc.log").exists():
        return (root / f"{label}.gc.log").read_text()
    if (root / f"{label}.gc.log.gz").exists():
        return gzip.decompress((root / f"{label}.gc.log.gz").read_bytes()).decode()
    return ""


def s6() -> None:
    root = DATA / "s6"
    labels = sorted({p.name.removesuffix(".run.jsonl") for p in root.glob("*.run.jsonl")}) if root.exists() else []
    if not labels:
        return
    print("### Fuseki alone (S-6's run.sh)\n")
    print(
        "| run | anon MiB, median (max): idle | 1 client | 16 clients | bulk | pages/s 1 / 16 | bulk s: dictionary, "
        "edges | GC pauses: young / mixed / full / System.gc() | max heap after a pause MiB | NMT heap after bulk MiB |"
    )
    print("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for label in labels:
        phases: dict[str, list[float]] = defaultdict(list)
        for line in (root / f"{label}.mem.tsv").read_text().splitlines():
            f = line.split("\t")
            if len(f) >= 7 and f[3]:
                phases[f[0]].append(int(f[3]) / MIB)
        mem = [
            f"{statistics.median(phases[p]):,.0f} ({max(phases[p]):,.0f})" if phases.get(p) else "—"
            for p in ("idle", "load-1", "load-16", "bulk")
        ]
        run: dict = {}
        for line in (root / f"{label}.run.jsonl").read_text().splitlines():
            if line.startswith("{"):
                d = json.loads(line)
                if "concurrency" in d:
                    run[f"c{d['concurrency']}"] = d
                else:
                    run.update(d)
        pps = " / ".join(f"{run[c]['pages_per_s']:.0f}" if run.get(c) else "—" for c in ("c1", "c16"))
        bulk = run.get("bulk") or []
        b = ", ".join(f"{x['s']:.0f}" for x in bulk) if run.get("bulk_rc") == 0 and len(bulk) == 2 else "**fail**"
        gc = gc_log(root, label)
        young = len(re.findall(r"Pause Young \((?:Normal|Concurrent Start|Prepare Mixed)\)", gc))
        mixed = gc.count("Pause Young (Mixed)")
        full = gc.count("Pause Full")
        after = [int(m) for m in re.findall(r"Pause (?:Young|Full) .*?->(\d+)M\(", gc)]
        nmt = (root / f"{label}.nmt-bulk.txt").read_text() if (root / f"{label}.nmt-bulk.txt").exists() else ""
        heap = re.search(r"Java Heap \(reserved=\d+KB, committed=(\d+)KB", nmt)
        committed = f"{int(heap[1]) / 1024:,.0f}" if heap else "—"
        print(
            f"| {label} | {' | '.join(mem)} | {pps} | {b} | {young} / {mixed} / {full} / {gc.count('System.gc()')} "
            f"| {max(after, default=0):,} | {committed} |"
        )
    print()


def bulk() -> None:
    runs = jsonl("bulk/runs.jsonl")
    if not runs:
        return
    print("### Bulk queries alone (bulk.sh)\n")
    print(
        "| run | heap | complete | dictionary, edges s | GC pauses: young / mixed / full | max heap after a pause MiB "
        "| peak anon MiB | OOM, restarts |"
    )
    print("| --- | --- | --- | --- | --- | --- | --- | --- |")
    for d in runs:
        times = ", ".join(f"{b['s']:.1f}" for b in d["bulk"])
        print(
            f"| {d['label']} | {d['heap']} | {'yes' if d['pass'] else '**no**'} | {times} "
            f"| {d['young']} / {d['mixed']} / {d['full']} | {d['max_after_pause_mib']:,} | {d['anon_max_mib']:,} "
            f"| {'yes' if d['oom_killed'] else 'no'}, {d['restarts']} |"
        )
    print()


if __name__ == "__main__":
    loads()
    steps()
    pages()
    s6()
    bulk()
