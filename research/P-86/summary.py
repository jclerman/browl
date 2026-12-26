"""Summarize one run (run.sh): times by stage, peak memory, disk, page times by phase, and the deletion of the old load.

Phases, from the job's state as sample.py read it: `before` the upload; each stage; and `after` ready. Requests count in
the phase in which they were sent.

Usage: python research/P-86/summary.py <label> ...
"""

import json
import re
import statistics
import sys
from pathlib import Path

DATA = Path(__file__).parent / "data"
MIB, GB = 1024**2, 1e9


def private(memory: dict) -> int:
    """Memory the kernel can't drop, as it can the store's cached pages: anonymous, swapped out or not."""
    return memory["anon"] + memory["swap"]


def percentiles(ms: list[float]) -> str:
    ordered = sorted(ms)
    p95 = ordered[min(len(ordered) - 1, round(0.95 * (len(ordered) - 1)))]
    return f"{statistics.median(ordered):6.0f} / {p95:6.0f} / {ordered[-1]:6.0f}"


def main(label: str) -> None:
    out = DATA / label
    samples = [json.loads(line) for line in Path(f"{out}.samples.jsonl").read_text().splitlines()]
    first = (samples[0]["job"] or {}).get("generation")
    # The phase of each sample, and when each began.
    phases: list[tuple[float, str]] = []
    for sample in samples:
        job = sample["job"]
        if job is None and phases:  # the state was being written, so it couldn't be read
            name = phases[-1][1]
        elif job is None or job["generation"] == first:
            name = "before"
        elif job["finished_at"]:
            name = "after"
        else:
            name = job["stage"]
        sample["phase"] = name
        if not phases or phases[-1][1] != name:
            phases.append((sample["t"], name))
    ends = [start for start, _ in phases[1:]] + [samples[-1]["t"]]
    print(f"== {label}")
    for (start, name), end in zip(phases, ends, strict=True):
        inside = [s for s in samples if start <= s["t"] < end or s["t"] == start]
        peaks = []
        for container in ("app", "fuseki"):
            seen = [s["mem"][container] for s in inside if s["mem"].get(container)]
            peaks.append(
                f"{container} anon+swap {max(map(private, seen)) / MIB:5.0f} ws {max(m['ws'] for m in seen) / MIB:5.0f}"
            )
        print(f"  {name:12} {end - start:6.0f} s  peak MiB: {'; '.join(peaks)}")
    upload = next((start for start, name in phases if name not in ("before",)), None)
    ready = next((start for start, name in phases if name == "after"), None)
    if upload and ready:
        print(f"  upload to ready {ready - upload:.0f} s")
    for container in samples[0]["mem"]:
        seen = [s["mem"][container] for s in samples if s["mem"].get(container)]
        print(
            f"  {container}: max anon+swap {max(map(private, seen)) / MIB:.0f} MiB, working set "
            f"{max(m['ws'] for m in seen) / MIB:.0f}, memory.peak {max(m['peak'] for m in seen) / MIB:.0f}, "
            f"swap {max(m['swap'] for m in seen) / MIB:.0f}, OOM kills {max(m['oom_kill'] for m in seen)}"
        )
    both = max(samples, key=lambda s: sum(private(s["mem"][c]) for c in ("app", "fuseki") if s["mem"].get(c)))
    total = sum(private(both["mem"][c]) for c in ("app", "fuseki") if both["mem"].get(c))
    print(f"  app and Fuseki together, max anon+swap {total / MIB:.0f} MiB, in {both['phase']}")
    fuseki = [line.split("\t") for line in Path(f"{out}.fuseki.tsv").read_text().splitlines()]
    fuseki = [row for row in fuseki if len(row) >= 4 and row[1]]
    print(f"  Fuseki's JVM: max RSS {max(int(r[1]) for r in fuseki) / 1024:.0f} MiB, RssAnon "
          f"{max(int(r[2]) for r in fuseki) / 1024:.0f} MiB; deleted files mapped, max "
          f"{max(int(r[3]) for r in fuseki)}, at the end {fuseki[-1][3]}")  # fmt: skip
    if "vm" in samples[0]:
        lowest = min(samples, key=lambda s: s["vm"]["MemAvailable"])
        waited = samples[-1]["vm"]["waited_s"] - samples[0]["vm"]["waited_s"]
        swap = min(s["vm"]["SwapFree"] for s in samples)
        print(f"  the VM: least MemAvailable {lowest['vm']['MemAvailable'] / MIB:.0f} MiB, in {lowest['phase']}; "
              f"least free swap {swap / MIB:.0f}; waited for memory {waited:.0f} s")  # fmt: skip
    full = [tuple(map(int, m)) for m in re.findall(r"Pause Full.*?(\d+)M->(\d+)M", Path(f"{out}.gc.log").read_text())]
    if full:
        print(f"  Fuseki's full collections: {len(full)}, leaving at most {max(a for _, a in full)} MiB (live data)")
    heap = re.findall(r"(\d+)M->(\d+)M\((\d+)M\)", Path(f"{out}.gc.log").read_text())
    if heap:
        print(f"  Fuseki's heap: max before a GC {max(int(b) for b, _, _ in heap)} MiB, max after one "
              f"{max(int(a) for _, a, _ in heap)}, max committed {max(int(c) for _, _, c in heap)}")  # fmt: skip
    # Disk: by volume and in all, allocated.
    kinds = {"fuseki": ("store",), "data": ("derived", "usages"), "jobs": ("uploads",)}

    def size(sample: dict, prefixes: tuple[str, ...]) -> int:
        return sum(v for k, v in sample["disk"].items() if k.split("/")[0] in prefixes)

    for volume, prefixes in {**kinds, "all": tuple(p for each in kinds.values() for p in each)}.items():
        peak = max(samples, key=lambda s: size(s, prefixes))
        print(f"  disk, {volume}: start {size(samples[0], prefixes) / GB:.2f} GB, peak {size(peak, prefixes) / GB:.2f} "
              f"in {peak['phase']}, end {size(samples[-1], prefixes) / GB:.2f}")  # fmt: skip
    used = max(samples, key=lambda s: s["disk"]["vm_used"])
    start = samples[0]["disk"]["vm_used"]
    print(f"  the VM's disk, with deleted files still open: peak {(used['disk']['vm_used'] - start) / GB:+.2f}"
          f" GB in {used['phase']}, end {(samples[-1]['disk']['vm_used'] - start) / GB:+.2f}")  # fmt: skip
    if Path(f"{out}.app.tsv").exists():
        for name in ("app", "fuseki"):
            held: dict[str, int] = {}
            for row in (line.split("\t") for line in Path(f"{out}.{name}.tsv").read_text().splitlines()):
                sums: dict[str, int] = {}
                for each in row[4].split() if len(row) > 4 else ():
                    bytes_, _, path = each.partition(":")
                    where = str(Path(path).parent)
                    sums[where] = sums.get(where, 0) + int(bytes_)
                held = {where: max(held.get(where, 0), sums.get(where, 0)) for where in {*held, *sums}}
            shown = ", ".join(f"{where} {size_ / GB:.2f} GB" for where, size_ in sorted(held.items()))
            print(f"  deleted files {name} held open, max: {shown or 'none'}")
    seen_entries: dict[str, list] = {}
    for sample in samples:
        for entry, bytes_ in sample["disk"].items():
            if entry != "vm_used":
                each = seen_entries.setdefault(entry, [sample["t"], 0, 0, 0])
                each[1] = max(each[1], bytes_)
                each[2], each[3] = sample["t"], sample["disk"]["vm_used"]
    base = upload or samples[0]["t"]
    for entry, (start, peak_, last, used) in sorted(seen_entries.items()):
        gone = "" if last == samples[-1]["t"] else f"; gone after {last - base:.0f} s"
        if gone:
            after = next(s for s in samples if s["t"] > last)
            later = next((s for s in samples if s["t"] > last + 5), samples[-1])
            gone += f", the VM's disk {(used - after['disk']['vm_used']) / GB:+.2f} GB freed then, "
            gone += f"{(used - later['disk']['vm_used']) / GB:+.2f} after 5 s more"
        print(f"    {entry:20} max {peak_ / GB:.2f} GB, from {start - base:.0f} s{gone}")
    path = Path(f"{out}.requests.jsonl")
    if not path.exists():
        return
    requests = [json.loads(line) for line in path.read_text().splitlines()]
    print("  pages: phase, kind: n, median / p95 / max ms, others than 200; most in progress")
    marks = [start for start, _ in phases]
    for request in requests:
        index = sum(mark <= request["t"] for mark in marks) - 1
        request["phase"] = phases[max(index, 0)][1]
    for name in dict.fromkeys(name for _, name in phases):
        for kind in ("all", "overview", "usage", "tree", "suggest", "search"):
            inside = [r for r in requests if r["phase"] == name and kind in ("all", r["kind"])]
            good = [r["ms"] for r in inside if r["status"] in (200, 303)]
            others: dict = {}
            for r in inside:
                if r["status"] != 200:
                    others[r["status"]] = others.get(r["status"], 0) + 1
            if inside:
                times = percentiles(good) if good else "-"
                waiting = max(r["waiting"] for r in inside)
                print(f"    {name:12} {kind:9} {len(inside):5}  {times}  {others or ''}  {waiting}")
    refused = [r["t"] for r in requests if r["status"] == 503]
    if refused:
        back = min((r["t"] for r in requests if r["t"] > max(refused) and r["status"] == 200), default=None)
        print(f"  503 from {min(refused) - base:.0f} s to {max(refused) - base:.0f} s; "
              f"back at {'-' if back is None else f'{back - base:.0f}'} s; {len(refused)} requests")  # fmt: skip


if __name__ == "__main__":
    for each in sys.argv[1:]:
        main(each)
