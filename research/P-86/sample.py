"""Sample a load's resources about once a second, as JSON lines on stdout, until killed (run.sh).

Runs in a container of its own, so it adds nothing to the containers it measures: with the host's cgroups mounted
read-only (`--cgroupns host`, /sys/fs/cgroup), and the stack's volumes at /data, /data/uploads and /fuseki. Each line
has the time and:

- `job`: the job's generation, stage, detail, stop_serving, whether it has finished and where it failed; `served`: the
  served generation.
- `mem`: for each container given, from its cgroup: `anon`, `file`, `current` and `peak` (memory.peak, since the
  container started), `ws` (`current` less `inactive_file`, what `docker stats` shows), `swap`, and `oom_kill` from
  memory.events; in bytes.
- `vm`: the Docker VM's MemAvailable and SwapFree in bytes, and the seconds since boot in which some process waited for
  memory (/proc/pressure/memory).
- `disk`: for each volume, the bytes allocated (`st_blocks`) to each of its entries: `store/<n>`, `derived/<n>`,
  `usages/<n>`, `uploads/<n>`; and `vm_used`, the used bytes of the file system the volumes are on, which counts
  deleted files that are still open, but also anything else Docker writes.

Usage: python sample.py <name>=<container id> ...
"""

import json
import os
import sqlite3
import sys
import time
from pathlib import Path

CGROUPS = Path("/sys/fs/cgroup")
FIELDS = "generation, stage, detail, stop_serving, finished_at, failed_stage"
DIRS = {"store": Path("/fuseki/databases"), "derived": Path("/data/derived"), "usages": Path("/data/usages"),
        "uploads": Path("/data/uploads")}  # fmt: skip


def allocated(path: Path) -> int:
    total = 0
    try:
        if not path.is_dir():
            return path.stat().st_blocks * 512
        for entry in path.iterdir():
            total += allocated(entry)
    except FileNotFoundError:  # deleted meanwhile
        pass
    return total


def disk() -> dict:
    sizes = {}
    for kind, directory in DIRS.items():
        try:
            entries = list(directory.iterdir())
        except FileNotFoundError:
            continue
        for entry in entries:
            size = allocated(entry)
            if size > 1_000_000:
                sizes[f"{kind}/{entry.name}"] = size
    vfs = os.statvfs("/fuseki")
    return {**sizes, "vm_used": (vfs.f_blocks - vfs.f_bfree) * vfs.f_frsize}


def memory(cgroup: Path) -> dict:
    stat = dict(line.split() for line in (cgroup / "memory.stat").read_text().splitlines())
    events = dict(line.split() for line in (cgroup / "memory.events").read_text().splitlines())
    current = int((cgroup / "memory.current").read_text())
    return {
        "anon": int(stat["anon"]),
        "file": int(stat["file"]),
        "current": current,
        "ws": current - int(stat["inactive_file"]),
        "peak": int((cgroup / "memory.peak").read_text()),
        "swap": int((cgroup / "memory.swap.current").read_text()),
        "oom_kill": int(events["oom_kill"]),
    }


def vm() -> dict:
    info = dict(line.split(":") for line in Path("/proc/meminfo").read_text().splitlines())
    waited = Path("/proc/pressure/memory").read_text().split("total=")[1].split()[0]
    return {
        **{key: int(info[key].split()[0]) * 1024 for key in ("MemAvailable", "SwapFree")},
        "waited_s": round(int(waited) / 1e6, 1),
    }


def job() -> dict:
    try:
        db = sqlite3.connect("file:/data/state.sqlite3?mode=ro", uri=True, timeout=0.2)
        try:
            row = db.execute(f"SELECT {FIELDS} FROM job").fetchone()
            served = db.execute("SELECT generation FROM served").fetchone()
        finally:
            db.close()
    except sqlite3.OperationalError:
        return {"job": None, "served": None}
    return {"job": dict(zip(FIELDS.split(", "), row, strict=True)) if row else None, "served": served and served[0]}


groups = {}
for argument in sys.argv[1:]:
    name, _, container = argument.partition("=")
    groups[name] = next(path for path in CGROUPS.rglob(f"*{container}*") if (path / "memory.stat").exists())
while True:
    start = time.time()
    mem = {}
    for name, group in groups.items():
        try:
            mem[name] = memory(group)
        except (FileNotFoundError, OSError):  # restarted: its cgroup is new, or not there yet
            mem[name] = None
    print(json.dumps({"t": round(start, 2), **job(), "mem": mem, "vm": vm(), "disk": disk()}), flush=True)
    time.sleep(max(0.0, 1 - (time.time() - start)))
