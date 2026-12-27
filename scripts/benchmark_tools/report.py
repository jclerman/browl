"""Print the results of benchmark runs that `run` saved: a column for each run, then each run's CPU use.

Usage: `poetry run python -m scripts.benchmark_tools.report RESULTS.json...`
"""

import json
import sys
from itertools import pairwise
from pathlib import Path
from typing import Any

CONTAINERS = ("app", "fuseki", "sandbox")
STAGES = {"uploading": "Upload", "imports": "Reading", "reasoning": "Reasoning", "loading": "Building the triple store",
          "pre-caching": "Pre-caching"}  # fmt: skip
SHORTEST_PHASE_S = 0.5  # with four samples a second, a shorter phase has too few to say anything

type Sample = dict[str, Any]
type Result = dict[str, Any]


def cpu_use(samples: list[Sample], container: str, start: float, end: float) -> tuple[float, float]:
    """Return the average cores a container used between two times, and the share of periods it was throttled in.

    The times are widened to the samples around them.
    """
    first = max((sample for sample in samples if sample["t"] <= start), key=lambda s: s["t"], default=samples[0])
    last = min((sample for sample in samples if sample["t"] >= end), key=lambda s: s["t"], default=samples[-1])
    before, after = first[container], last[container]
    seconds = last["t"] - first["t"]
    periods = after["nr_periods"] - before["nr_periods"]
    cores = (after["usage_usec"] - before["usage_usec"]) / 1e6 / seconds if seconds else 0.0
    return cores, (after["nr_throttled"] - before["nr_throttled"]) / periods if periods else 0.0


def phases(result: Result) -> list[tuple[str, float, float]]:
    """Return a run's phases, each with its start and end: the load's stages, the Usage table and the queries."""
    names = [*STAGES.values()]
    ends = [result["started_at"]]
    for stage in STAGES:
        ends.append(ends[-1] + result["stage_seconds"].get(stage, 0.0))
    found = [(name, *times) for name, times in zip(names, pairwise(ends), strict=True)]
    found.append(("Usage tabs' table", result["finished_at"], result["usage_table_at"]))
    for view, queries in result["queries"].items():
        found += [(f"{kind}, {view}", times["start"], times["end"]) for kind, times in queries.items()]
    return found


def rows(result: Result) -> dict[str, str]:
    """Return a run's measures, by name, as text."""
    seconds = result["stage_seconds"]
    table = {
        "Triples": f"{result['triples']:,}",
        "Load, upload to serving": f"{result['finished_at'] - result['started_at']:.1f} s",
        **{f"… {name}": f"{seconds.get(stage, 0):.1f} s" for stage, name in STAGES.items()},
        "Usage tabs' table": f"{result['usage_table_at'] - result['finished_at']:.1f} s",
    }
    for when, memory in result["memory_mib"].items():
        table[f"Memory, {when}"] = f"{sum(memory.values()) / 1024:.2f} GiB"
        table |= {f"… {name}": f"{mib:.0f} MiB" for name, mib in ((f"{c}, {when}", memory[c]) for c in CONTAINERS)}
    table |= {f"Disk, {name}": f"{mib} MiB" for name, mib in result["disk_mib"].items()}
    for view, queries in result["queries"].items():
        for kind, times in queries.items():
            table[f"{kind}, {view}: p50 / p95 / max"] = " / ".join(f"{times[key]:.0f}" for key in ("p50", "p95", "max"))
    return table


def main(paths: list[Path]) -> None:
    """Print the results in the files."""
    results = [json.loads(path.read_text()) for path in paths]
    columns = [rows(result) for result in results]
    for name in columns[0]:
        print(f"{name:52}" + "".join(f"{column[name]:>18}" for column in columns))
    for path, result in zip(paths, results, strict=True):
        print(f"\n{path.stem}: average cores used, of {result['cpus']} (share of periods throttled)")
        for name, start, end in phases(result):
            if end - start >= SHORTEST_PHASE_S:
                cells = []
                for container in CONTAINERS:
                    cores, throttled = cpu_use(result["cpu_samples"], container, start, end)
                    cells.append(f"{container} {cores:.2f} ({throttled:.0%})")
                print(f"{name:40}" + "".join(f"{cell:>22}" for cell in cells))


if __name__ == "__main__":
    main([Path(argument) for argument in sys.argv[1:]])
