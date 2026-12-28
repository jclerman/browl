"""Print containers' cumulative CPU counters as JSON lines, four times a second, until killed.

`run` starts it in a container of its own, so it adds nothing to those it measures, with the host's cgroups mounted
read-only at /sys/fs/cgroup. Each line has the time, `t`, and for each container the counters of its cgroup's `cpu.stat`
that `COUNTERS` names. Only the standard library is used, and nothing of browl's.

Usage: `python sample_cpu.py NAME=CONTAINER_ID...`
"""

import json
import sys
import time
from pathlib import Path

CGROUPS = Path("/sys/fs/cgroup")
INTERVAL_S = 0.25
COUNTERS = ("usage_usec", "nr_periods", "nr_throttled")


def counters(cgroup: Path) -> dict[str, int]:
    """Return a cgroup's CPU counters."""
    stat = dict(line.split() for line in (cgroup / "cpu.stat").read_text().splitlines())
    return {name: int(stat[name]) for name in COUNTERS}


def main(arguments: list[str]) -> None:
    """Sample the containers given as `NAME=CONTAINER_ID`."""
    cgroups = {}
    for argument in arguments:
        name, _, container = argument.partition("=")
        cgroups[name] = next(path for path in CGROUPS.rglob(f"*{container}*") if (path / "cpu.stat").exists())
    while True:
        start = time.time()
        print(json.dumps({"t": start, **{name: counters(path) for name, path in cgroups.items()}}), flush=True)
        time.sleep(max(0.0, INTERVAL_S - (time.time() - start)))


if __name__ == "__main__":
    main(sys.argv[1:])
