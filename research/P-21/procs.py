"""Per-process CPU and memory of P-21's stack over a window: the app container's uvicorn process and render workers,
and Fuseki's JVM, from each process's /proc/<pid>/stat (CPU time) and /proc/<pid>/status (VmRSS), read with
`docker exec` before and after the window. Prints one JSON line.

Usage (on the host): python3 research/P-21/procs.py SECONDS [--delay S] [--label L]
    --delay waits before the window starts, e.g. to skip a load point's warm-up.
"""

import argparse
import json
import subprocess
import time

CONTAINERS = ("browl-p21-app-1", "browl-p21-fuseki-1")
TICKS = 100  # USER_HZ, Linux's clock ticks per second in /proc/<pid>/stat
SNAPSHOT = (
    'for p in /proc/[0-9]*; do [ -r "$p/stat" ] || continue; '
    'printf "%s\\t%s\\t%s\\t" "${p#/proc/}" "$(cut -d" " -f14,15 "$p/stat" 2>/dev/null)" '
    '"$(grep VmRSS "$p/status" 2>/dev/null | tr -s " " | cut -d" " -f2)"; '
    'tr "\\0" " " < "$p/cmdline" | cut -c1-100; echo; done'
)


def snapshot() -> dict[tuple[str, str], dict]:
    out = {}
    for container in CONTAINERS:
        text = subprocess.run(
            ["docker", "exec", container, "sh", "-c", SNAPSHOT], capture_output=True, text=True, check=True
        ).stdout
        for line in text.splitlines():
            parts = line.split("\t")
            if len(parts) < 4 or not parts[1].strip():
                continue
            pid, ticks, rss, cmd = parts[0], parts[1], parts[2], parts[3]
            if not cmd.strip() or "/proc/" in cmd:
                continue
            utime, stime = map(int, ticks.split())
            out[container, pid] = {"ticks": utime + stime, "rss_kib": int(rss) if rss else None, "cmd": cmd.strip()}
    return out


def role(container: str, cmd: str) -> str:
    if container.endswith("fuseki-1"):
        return "fuseki"
    if "uvicorn" in cmd:
        return "uvicorn"
    if "render_worker" in cmd:
        return "render worker"
    return cmd.split()[0]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("seconds", type=float)
    parser.add_argument("--delay", type=float, default=0)
    parser.add_argument("--label", default="")
    args = parser.parse_args()
    time.sleep(args.delay)
    t0, a = time.monotonic(), snapshot()
    start = time.time()
    time.sleep(args.seconds)
    t1, b = time.monotonic(), snapshot()
    procs = []
    for key, after in sorted(b.items()):
        before = a.get(key)
        if before is None:
            continue
        procs.append(
            {
                "container": key[0],
                "pid": int(key[1]),
                "role": role(key[0], after["cmd"]),
                "cpu_pct": round((after["ticks"] - before["ticks"]) / TICKS / (t1 - t0) * 100, 1),
                "rss_mib": round(after["rss_kib"] / 1024, 1) if after["rss_kib"] else None,
            }
        )
    print(json.dumps({"label": args.label, "start": round(start, 1), "seconds": round(t1 - t0, 1), "procs": procs}))


if __name__ == "__main__":
    main()
