"""Summarize the comparison's data as Markdown tables (README): loads, load steps, page throughput, memory.

Two stages. `--extract` reads the raw files the scripts wrote (memory samples, GC logs, NMT summaries, the load jobs'
progress records), plain or gzipped, and writes what the tables need from them to `data/derived/`, one JSON line per
run: unrounded, so the tables come out the same either way. The raw files aren't committed; `data/derived/` is.
Without `--extract`, it prints the tables from `data/derived/` and the committed results:

- Loads (`data/loads.jsonl`; `derived/loads.jsonl` from `load.mem.tsv`): each load's stage times, upload to ready and
  to the usage table, the store's size, and each container's peak anon memory (cgroup) while it ran.
- Load steps (`derived/steps.jsonl` from `load.steps.jsonl`): each step's time, from the job's progress records
  (jobwatch.py): a step runs from its first record to the next step's. browl records progress at most every 2 s, so a
  step under 2 s may not appear, and its time is counted in the step before.
- Pages (`data/pages.jsonl`, `data/pages.host.tsv`; `derived/pages.jsonl` from `pages.mem.tsv`): per ontology, version
  and client count, the median of the repeats and their range, with each point's mean CPU of app and Fuseki and
  Fuseki's peak anon memory over the point's measured window; and per run, the System.gc() calls and host load average.
- Fuseki's memory (S-6's run.sh results in `data/s6/<label>.run.jsonl`; `derived/s6.jsonl` from its memory samples, GC
  log and NMT summaries): per run, cgroup anon (median / max) idle, under 1- and 16-client load and during the bulk
  queries; direct pages/s; bulk times; GC pauses by kind (young, mixed, full and `System.gc()`), the largest heap left
  after a pause, and NMT's committed heap after the bulk queries. It also keeps NMT's direct buffers ("Other") idle,
  under 16-client load and after the bulk queries, which the README cites.
- Bulk queries alone (`data/bulk/runs.jsonl`, bulk.sh): per run, the heap, whether both queries completed, their times,
  GC pauses by kind, the largest heap after a pause and the peak anon memory.

Labels are `<onto>-<version>-<run>`, e.g. `ub-62-r1`. Usage: python3 research/jena-6.4.0/summary.py [--extract]
"""

import gzip
import itertools
import json
import re
import statistics
import sys
from collections import defaultdict
from pathlib import Path

DATA = Path(__file__).parent / "data"
DERIVED = DATA / "derived"
MIB = 2**20
ONTO = {"ub": "Uberon", "nc": "NCBITaxon"}
VERSION = {"62": "6.2.0", "64": "6.4.0", "64j25": "6.4.0, Fuseki on Java 25"}
NMT_PHASES = ("idle", "load-16", "bulk")


def parts(label: str) -> tuple[str, str, str]:
    onto, version, run = label.split("-", 2)
    return onto, version, run


def text(path: Path) -> str:
    """A data file's text, from `path` or its gzipped copy `<path>.gz`; empty if neither exists."""
    if path.exists():
        return path.read_text()
    gz = path.with_name(path.name + ".gz")
    return gzip.decompress(gz.read_bytes()).decode() if gz.exists() else ""


def jsonl(name: str) -> list[dict]:
    return [json.loads(line) for line in text(DATA / name).splitlines() if line.strip()]


def write_derived(name: str, rows: list[dict]) -> None:
    DERIVED.mkdir(exist_ok=True)
    (DERIVED / name).write_text("".join(json.dumps(r) + "\n" for r in rows))
    print(f"wrote {len(rows)} rows to {(DERIVED / name).relative_to(DATA.parent)}")


def mem_samples(name: str) -> list[tuple[float, str, str, float, int]]:
    """time, phase, container, CPU %, anon bytes."""
    out = []
    for line in text(DATA / name).splitlines():
        f = line.split("\t")
        if len(f) >= 7 and f[4]:
            out.append((float(f[0]), f[1], f[2].removesuffix("-1"), float(f[3]), int(f[4])))
    return out


def spread(values: list[float], fmt: str = "{:.1f}") -> str:
    if len(values) == 1:
        return fmt.format(values[0])
    return f"{fmt.format(statistics.median(values))} [{fmt.format(min(values))}–{fmt.format(max(values))}]"


# Extraction: raw files → data/derived/


def extract_loads() -> None:
    """Each load's peak anon bytes per container."""
    samples = mem_samples("load.mem.tsv")
    rows = []
    for d in jsonl("loads.jsonl"):
        peak: dict[str, int] = defaultdict(int)
        for _t, phase, c, _cpu, anon in samples:
            if phase == f"load:{d['label']}":
                peak[c] = max(peak[c], anon)
        rows.append({"label": d["label"], "peak_anon_bytes": dict(peak)})
    write_derived("loads.jsonl", rows)


def step_key(r: dict) -> str:
    detail = r["detail"] or ""
    if r["stage"] == "ready":
        return "usage table (background, after ready)"
    if m := re.match(r"Hook \d+ of \d+, (\w+)", detail):
        return f"pre-caching: {m[1]}"
    detail = re.sub(r" · .*", "", detail)
    detail = re.sub(r"\d[\d,]*", "N", detail)
    return f"{r['stage']}: {detail}" if detail else r["stage"]


def extract_steps() -> None:
    """Each load's time per step, in the order the steps ran."""
    by_label: dict[str, list[dict]] = defaultdict(list)
    for r in jsonl("load.steps.jsonl"):
        by_label[r["label"]].append(r)
    rows = []
    for label, records in by_label.items():
        seq: list[tuple[str, float]] = []
        for r in records:
            k = step_key(r)
            if not seq or seq[-1][0] != k:
                seq.append((k, r["t"]))
        per: dict[str, float] = defaultdict(float)
        for (k, t), (_, t_next) in itertools.pairwise(seq):
            per[k] += t_next - t
        rows += [{"label": label, "step": k, "s": s} for k, s in per.items()]
    write_derived("steps.jsonl", rows)


def extract_pages() -> None:
    """Each page point's mean CPU (app, Fuseki) and Fuseki's peak anon bytes over its measured window."""
    samples = mem_samples("pages.mem.tsv")
    rows = []
    for d in jsonl("pages.jsonl"):
        window = [s for s in samples if s[1] == f"pages:{d['label']}" and d["start"] <= s[0] <= d["end"]]
        rows.append(
            {
                "label": d["label"],
                "ranking": d["ranking"],
                "clients": d["clients"],
                "fuseki_cpu": statistics.fmean([s[3] for s in window if s[2] == "fuseki"] or [0]),
                "app_cpu": statistics.fmean([s[3] for s in window if s[2] == "app"] or [0]),
                "fuseki_anon_bytes": max([s[4] for s in window if s[2] == "fuseki"] or [0]),
            }
        )
    write_derived("pages.jsonl", rows)


def nmt_committed_kb(nmt: str, category: str) -> int | None:
    m = re.search(rf"{re.escape(category)} \(reserved=\d+KB, committed=(\d+)KB", nmt)
    return int(m[1]) if m else None


def extract_s6() -> None:
    """Each S-6 run's anon memory per phase, GC pauses by kind, and NMT's committed heap and direct buffers."""
    root = DATA / "s6"
    rows = []
    for label in s6_labels():
        phases: dict[str, list[float]] = defaultdict(list)
        for line in text(root / f"{label}.mem.tsv").splitlines():
            f = line.split("\t")
            if len(f) >= 7 and f[3]:
                phases[f[0]].append(int(f[3]) / MIB)
        gc = text(root / f"{label}.gc.log")
        nmt = {p: text(root / f"{label}.nmt-{p}.txt") for p in NMT_PHASES}
        rows.append(
            {
                "label": label,
                "anon_mib": {p: [statistics.median(v), max(v)] for p, v in phases.items()},
                "young": len(re.findall(r"Pause Young \((?:Normal|Concurrent Start|Prepare Mixed)\)", gc)),
                "mixed": gc.count("Pause Young (Mixed)"),
                "full": gc.count("Pause Full"),
                "system_gc": gc.count("System.gc()"),
                "max_after_pause_mib": max(
                    (int(m) for m in re.findall(r"Pause (?:Young|Full) .*?->(\d+)M\(", gc)), default=0
                ),
                "nmt_heap_committed_kb_after_bulk": nmt_committed_kb(nmt["bulk"], "Java Heap"),
                "nmt_other_committed_kb": {p: nmt_committed_kb(nmt[p], "Other") for p in NMT_PHASES},
            }
        )
    write_derived("s6.jsonl", rows)


# Tables: data/derived/ and the committed results → Markdown


def derived(name: str) -> dict:
    """data/derived/<name>, by label (or by label, ranking and clients for pages)."""
    rows = jsonl(f"derived/{name}")
    if name == "pages.jsonl":
        return {(r["label"], r["ranking"], r["clients"]): r for r in rows}
    return {r["label"]: r for r in rows}


def loads() -> None:
    peaks = derived("loads.jsonl")
    print("### Loads\n")
    print(
        "| load | uploading | imports | loading | pre-caching | upload → ready | → usage table | store MB "
        "| peak anon MiB: app / sandbox / Fuseki | System.gc() | host load before |"
    )
    print("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for d in sorted(jsonl("loads.jsonl"), key=lambda d: (d["label"][:2], d["start"])):
        s = d["stage_seconds"]
        peak = peaks.get(d["label"], {}).get("peak_anon_bytes", {})
        mem = " / ".join(f"{peak[c] / MIB:,.0f}" if c in peak else "—" for c in ("app", "sandbox", "fuseki"))
        print(
            f"| {d['label']} | {s['uploading']:.1f} | {s['imports']:.1f} | {s['loading']:.1f} | {s['pre-caching']:.1f} "
            f"| {d['upload_to_ready_s']:.1f} | {d['upload_to_usage_table_s']:.1f} | {d['store'].split()[0]} | {mem} "
            f"| {d['fuseki_system_gc']} | {d['loadavg_before'].strip('{} ').split()[0]} |"
        )
    print()


def steps() -> None:
    times: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))  # onto-version → step → s
    order: dict[str, list[str]] = defaultdict(list)
    for r in jsonl("derived/steps.jsonl"):
        onto, version, _ = parts(r["label"])
        times[onto + version][r["step"]].append(r["s"])
        if r["step"] not in order[onto]:
            order[onto].append(r["step"])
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
    windows = derived("pages.jsonl")
    points: dict[tuple, list[dict]] = defaultdict(list)
    for d in jsonl("pages.jsonl"):
        onto, version, run = parts(d["label"])
        if run.startswith("quick") or run.endswith("warmup"):
            continue
        w = windows[d["label"], d["ranking"], d["clients"]]
        d["fuseki_cpu"], d["app_cpu"] = w["fuseki_cpu"], w["app_cpu"]
        d["fuseki_anon"] = w["fuseki_anon_bytes"] / MIB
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
    for line in text(DATA / "pages.host.tsv").splitlines():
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


def s6_labels() -> list[str]:
    root = DATA / "s6"
    return sorted({p.name.removesuffix(".run.jsonl") for p in root.glob("*.run.jsonl")}) if root.exists() else []


def s6() -> None:
    root = DATA / "s6"
    labels = s6_labels()
    if not labels:
        return
    runs6 = derived("s6.jsonl")
    print("### Fuseki alone (S-6's run.sh)\n")
    print(
        "| run | anon MiB, median (max): idle | 1 client | 16 clients | bulk | pages/s 1 / 16 | bulk s: dictionary, "
        "edges | GC pauses: young / mixed / full / System.gc() | max heap after a pause MiB | NMT heap after bulk MiB |"
    )
    print("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for label in labels:
        r6 = runs6[label]
        mem = [
            f"{r6['anon_mib'][p][0]:,.0f} ({r6['anon_mib'][p][1]:,.0f})" if r6["anon_mib"].get(p) else "—"
            for p in ("idle", "load-1", "load-16", "bulk")
        ]
        run: dict = {}
        for line in text(root / f"{label}.run.jsonl").splitlines():
            if line.startswith("{"):
                d = json.loads(line)
                if "concurrency" in d:
                    run[f"c{d['concurrency']}"] = d
                else:
                    run.update(d)
        pps = " / ".join(f"{run[c]['pages_per_s']:.0f}" if run.get(c) else "—" for c in ("c1", "c16"))
        bulk = run.get("bulk") or []
        b = ", ".join(f"{x['s']:.0f}" for x in bulk) if run.get("bulk_rc") == 0 and len(bulk) == 2 else "**fail**"
        heap = r6["nmt_heap_committed_kb_after_bulk"]
        committed = f"{heap / 1024:,.0f}" if heap else "—"
        gcs = f"{r6['young']} / {r6['mixed']} / {r6['full']} / {r6['system_gc']}"
        print(f"| {label} | {' | '.join(mem)} | {pps} | {b} | {gcs} | {r6['max_after_pause_mib']:,} | {committed} |")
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
    if sys.argv[1:] == ["--extract"]:
        extract_loads()
        extract_steps()
        extract_pages()
        extract_s6()
    elif sys.argv[1:]:
        sys.exit("usage: summary.py [--extract]")
    else:
        loads()
        steps()
        pages()
        s6()
        bulk()
