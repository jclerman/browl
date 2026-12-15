"""Summarize a memory-sample file (phase, container, docker stats MemUsage per line): median and max MiB per phase.

S-5b's memsample.sh adds a fourth column, the cgroup's anonymous memory in bytes, summarized the same way as `anon_`,
and a fifth, the sample's time, which gives each phase's peak total over all its containers, as a `total` row.

Usage: python3 research/S-5/memsummary.py <mem.tsv>
"""

import json
import re
import statistics
import sys
from collections import defaultdict
from pathlib import Path


def mib(s: str) -> float:
    n, u = re.match(r"([\d.]+)\s*(\w+)", s.strip()).groups()  # type: ignore[union-attr]
    return float(n) * {"B": 1 / 2**20, "kB": 1 / 1024, "KiB": 1 / 1024, "MiB": 1, "MB": 1, "GiB": 1024, "GB": 1024}[u]


samples: dict[tuple[str, str], list[float]] = defaultdict(list)
anon: dict[tuple[str, str], list[float]] = defaultdict(list)
totals: dict[tuple[str, str], float] = defaultdict(float)  # (phase, time) → MiB over all containers
for line in Path(sys.argv[1]).read_text().splitlines():
    parts = line.rstrip("\n").split("\t")
    if len(parts) in (3, 4, 5):
        phase, name, usage = parts[:3]
        samples[(phase, name)].append(mib(usage.split("/")[0]))
        if len(parts) >= 4 and parts[3].isdigit():
            anon[(phase, name)].append(int(parts[3]) / 2**20)
        if len(parts) == 5:
            totals[(phase, parts[4])] += mib(usage.split("/")[0])
for (phase, name), v in samples.items():
    row = {"phase": phase, "container": name, "mib_median": round(statistics.median(v)), "mib_max": round(max(v))}
    if a := anon.get((phase, name)):
        row |= {"anon_mib_median": round(statistics.median(a)), "anon_mib_max": round(max(a))}
    print(json.dumps(row))
peaks: dict[str, list[float]] = defaultdict(list)
for (phase, _), total in totals.items():
    peaks[phase].append(total)
for phase, v in peaks.items():
    print(
        json.dumps(
            {"phase": phase, "container": "total", "mib_median": round(statistics.median(v)), "mib_max": round(max(v))}
        )
    )
