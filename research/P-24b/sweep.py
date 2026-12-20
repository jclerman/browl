"""P-24b's one-core sweep: whole-page throughput at 1, 2 and 4 clients, with the CPU each part of the stack used, and
optionally a py-spy profile of the app over the same window.

Each level runs pageload.py's `browl-page` target (a page's Overview HTML, its Usage tab's count, then its Usage panel,
one after another) from N clients for the given seconds. Around it, the script reads each container's cgroup
`cpu.stat` (CPU used, and how often the one-core limit held it back) and, in the app container, each process's and each
uvicorn thread's CPU ticks from /proc, and reports their use as a share of one core. It also reads the host's
/proc/stat (from the app container, so the kernel the containers run on: Docker Desktop's VM on a Mac, the machine
itself on Linux) for its CPUs' busy, I/O-wait and steal time, steal being what a shared cloud host's hypervisor gave
other tenants; the host's MemAvailable before and after; and the load generator's own CPU (its process's rusage).

With --profile, py-spy samples the app container's processes (uvicorn and the render workers, `--subprocesses`) at
--rate Hz from a sidecar in its PID namespace (pyspy/Dockerfile), from 2 s after the load starts to 2 s before it ends,
writing collapsed stacks to data/<label>-c<N>.txt; --idle includes threads that are waiting, not running.

Usage (from the repo root, the stack up: p24b.sh):
    poetry run python research/P-24b/sweep.py <label> [--levels 1 2 4] [--seconds 60] [--profile [--idle]]
Appends one JSON line per level to research/P-24b/data/sweep.jsonl.
"""

import argparse
import json
import os
import resource
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
PROJECT = "browl-p24b"
CONTAINERS = {"app": f"{PROJECT}-app-1", "fuseki": f"{PROJECT}-fuseki-1", "sandbox": f"{PROJECT}-sandbox-1"}
TICK = 100  # USER_HZ, ticks per second in /proc/<pid>/stat

# Prints the app container's processes and uvicorn's threads: "P|T pid comm-free fields after the comm".
PROCS = r"""
for p in /proc/[0-9]*; do
  s=$(cat $p/stat 2>/dev/null) || continue
  echo "P $(basename $p) x$(tr '\0\n' '  ' < $p/cmdline | cut -c1-80 | tr ' ' '_') ${s##*) }"
done
for t in /proc/1/task/*; do s=$(cat $t/stat) && echo "T $(basename $t) - ${s##*) }"; done
"""
# The host's CPU time (the first line of /proc/stat: user nice system idle iowait irq softirq steal, in ticks), its CPU
# count, and its MemAvailable (kB).
HOST = "head -1 /proc/stat; grep -c '^cpu[0-9]' /proc/stat; grep MemAvailable /proc/meminfo"


def sh(container: str, script: str) -> str:
    return subprocess.run(
        ["docker", "exec", container, "sh", "-c", script], check=True, capture_output=True, text=True
    ).stdout


def snapshot() -> dict:
    snap: dict = {"t": time.monotonic(), "cgroup": {}, "procs": {}, "threads": {}}
    cpu_line, cpus, mem = sh(CONTAINERS["app"], HOST).splitlines()
    snap["host"] = {"ticks": [int(x) for x in cpu_line.split()[1:9]], "cpus": int(cpus), "mem_kb": int(mem.split()[1])}
    for name, container in CONTAINERS.items():
        stat = dict(line.split() for line in sh(container, "cat /sys/fs/cgroup/cpu.stat").splitlines())
        snap["cgroup"][name] = {k: int(v) for k, v in stat.items()}
    for line in sh(CONTAINERS["app"], PROCS).splitlines():
        kind, pid, cmd, *fields = line.split()
        ticks = int(fields[11]) + int(fields[12])  # utime, stime: stat fields 14 and 15
        if kind == "P":
            role = "uvicorn" if pid == "1" else "render worker" if "render_worker" in cmd else None
            if role:
                snap["procs"][pid] = (role, ticks)
        else:
            snap["threads"][pid] = ticks
    return snap


def cpu_use(before: dict, after: dict) -> dict:
    """Each part's CPU over the window, as % of one core."""
    secs = after["t"] - before["t"]
    pct = lambda used_s: round(100 * used_s / secs, 1)  # noqa: E731
    out: dict = {"window_s": round(secs, 1)}
    for name in CONTAINERS:
        a, b = after["cgroup"][name], before["cgroup"][name]
        out[f"{name}_cpu_pct"] = pct((a["usage_usec"] - b["usage_usec"]) / 1e6)
        # The share of the CFS periods (100 ms each) in which the container used up its quota and was held back.
        periods = a["nr_periods"] - b["nr_periods"]
        out[f"{name}_throttled_periods_pct"] = round(100 * (a["nr_throttled"] - b["nr_throttled"]) / max(periods, 1), 1)
    workers = [
        after["procs"][pid][1] - ticks
        for pid, (role, ticks) in before["procs"].items()
        if role == "render worker" and pid in after["procs"]
    ]
    out["uvicorn_cpu_pct"] = pct((after["procs"]["1"][1] - before["procs"]["1"][1]) / TICK)
    out["render_workers_cpu_pct"] = [pct(w / TICK) for w in workers]
    out["event_loop_thread_cpu_pct"] = pct((after["threads"]["1"] - before["threads"]["1"]) / TICK)
    others = sum(after["threads"][t] - before["threads"].get(t, 0) for t in after["threads"] if t != "1")
    out["other_threads_cpu_pct"] = pct(others / TICK)
    # The host's CPUs, in cores used over the window: busy (all but idle and I/O wait), I/O wait, and steal.
    d = [a - b for a, b in zip(after["host"]["ticks"], before["host"]["ticks"], strict=True)]
    user, nice, system, _idle, iowait, irq, softirq, steal = d
    out["host_cpus"] = after["host"]["cpus"]
    out["host_busy_cores"] = round((user + nice + system + irq + softirq) / TICK / secs, 2)
    out["host_iowait_cores"] = round(iowait / TICK / secs, 2)
    out["host_steal_cores"] = round(steal / TICK / secs, 2)
    out["host_steal_pct"] = round(100 * steal / max(sum(d), 1), 1)  # of all the host's CPU time
    out["host_mem_available_mib"] = round(min(before["host"]["mem_kb"], after["host"]["mem_kb"]) / 1024)
    return out


def level(label: str, clients: int, seconds: int, iris: Path, profile: bool, idle: bool, rate: int) -> dict:
    env = os.environ | {"BROWL_URL": f"http://localhost:{os.environ.get('P24B_PORT', '8001')}"}
    cmd = [sys.executable, str(HERE / "pageload.py"), "browl-page", "radlex", str(clients), str(seconds), str(iris)]
    before = snapshot()
    children = resource.getrusage(resource.RUSAGE_CHILDREN)
    load = subprocess.Popen([*cmd, f"{label}-c{clients}"], env=env, stdout=subprocess.PIPE, text=True)
    spy = None
    if profile:
        time.sleep(2)
        out = f"{label}-c{clients}.txt"
        spy_cmd = ["py-spy", "record", "-p", "1", "--subprocesses", "--threads", "--format", "raw"]
        spy_cmd += ["-r", str(rate), "-d", str(seconds - 4), "-o", f"/out/{out}", *(["--idle"] if idle else [])]
        sidecar = ["docker", "run", "--rm", f"--pid=container:{CONTAINERS['app']}", "--cap-add", "SYS_PTRACE"]
        spy = subprocess.Popen(
            [*sidecar, "-v", f"{DATA}:/out", "browl-p24b-pyspy", *spy_cmd],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
    result = json.loads(load.communicate()[0])
    # The load generator's CPU: reaped children's rusage, now that it has ended (before the py-spy sidecar's client).
    used = resource.getrusage(resource.RUSAGE_CHILDREN)
    loadgen_s = used.ru_utime + used.ru_stime - children.ru_utime - children.ru_stime
    after = snapshot()
    record = result | {"run": label, "profiled": profile, "idle": idle} | cpu_use(before, after)
    record["loadgen_cpu_pct"] = round(100 * loadgen_s / record["window_s"], 1)
    if spy:
        spy_out = spy.communicate()[0]
        record["pyspy"] = next((ln for ln in spy_out.splitlines() if "Samples:" in ln), spy_out[-200:]).strip()
    return record


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("label")
    parser.add_argument("--levels", type=int, nargs="+", default=[1, 2, 4])
    parser.add_argument("--seconds", type=int, default=60)
    parser.add_argument("--iris", type=Path, default=DATA / "iris.txt")
    parser.add_argument("--profile", action="store_true")
    parser.add_argument("--idle", action="store_true")
    parser.add_argument("--rate", type=int, default=100)
    parser.add_argument("--pause", type=int, default=10, help="seconds between levels")
    args = parser.parse_args()
    for i, clients in enumerate(args.levels):
        if i:
            time.sleep(args.pause)
        record = level(args.label, clients, args.seconds, args.iris, args.profile, args.idle, args.rate)
        line = json.dumps(record)
        print(line, flush=True)
        with open(DATA / "sweep.jsonl", "a") as f:
            f.write(line + "\n")


if __name__ == "__main__":
    main()
