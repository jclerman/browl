"""Fold P-24b's py-spy profiles by role, draw them as flame graphs and summarise where the samples went.

py-spy's raw output (collapsed stacks, one per line, with a count) starts each stack with its process and thread. This
folds those into roles: the uvicorn process's event loop (its MainThread) and its thread pools (`asyncio_N`, the
default executor that `asyncio.to_thread` uses, and the named pools, by name less the number), and the render workers,
all three as one. Line numbers are dropped, so a function's samples merge.

For each profile data/<name>.txt, writes data/<name>.folded and flame/<name>.svg (FlameGraph's flamegraph.pl, in the
pyspy image), and prints: the samples by role, as cores (samples / rate / seconds); then, for the event loop, the
functions with the most samples in or under them (inclusive) and the most samples of their own (self, the leaf frame).

Usage (from the repo root): poetry run python research/P-24b/flame.py data/prof-c1.txt ... [--rate 100] [--seconds 56]
"""

import argparse
import re
import subprocess
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
LINENO = re.compile(r" \(([^():]+):\d+\)$")
THREAD = re.compile(r"^thread \(0x[0-9a-fA-F]+\)|^thread \(\d+\)")


def role(process: str, thread: str) -> tuple[str, str]:
    proc = (
        "render workers (3)" if "render_worker" in process else "uvicorn" if process.startswith("process 1:") else "?"
    )
    name = THREAD.sub("", thread).lstrip(": ").strip() or "?"
    name = re.sub(r"_\d+$", "", name)
    if proc == "uvicorn" and name == "MainThread":
        name = "MainThread (event loop)"
    elif name == "asyncio":
        name = "asyncio (to_thread pool)"
    return proc, name


def fold(raw: Path) -> Counter[tuple[str, ...]]:
    stacks: Counter[tuple[str, ...]] = Counter()
    for line in raw.read_text().splitlines():
        stack, _, count = line.rpartition(" ")
        process, thread, *frames = stack.split(";")
        if thread.startswith("process "):  # a child of uvicorn's (--subprocesses nests it): a render worker
            process, thread, *frames = thread, *frames
        frames = [LINENO.sub(r" (\1)", f) for f in frames]
        stacks[(*role(process, thread), *frames)] += int(count)
    return stacks


def svg(folded: Path, out: Path, title: str) -> None:
    out.parent.mkdir(exist_ok=True)
    args = ["--title", title, "--countname", "samples", "--width", "1800", "--minwidth", "0.5"]
    with folded.open() as src, out.open("w") as dst:
        subprocess.run(
            ["docker", "run", "--rm", "-i", "browl-p24b-pyspy", "flamegraph.pl", *args],
            stdin=src,
            stdout=dst,
            check=True,
        )


# The event loop's stages: a sample goes to the first rule, in this order, that any frame of its stack matches.
STAGES = [
    ("waiting for I/O (select)", lambda f: f.startswith("EpollSelector.select")),
    ("static_url (path checks, url_for)", lambda f: "(browl/static.py)" in f),
    ("render worker RSS check (/proc)", lambda f: f.startswith("process_rss ")),
    ("Jinja's template reload check", lambda f: f.startswith(("getmtime ", "FileSystemLoader.get_source.<locals>.up"))),
    ("render worker exchange (browl/render.py)", lambda f: "(browl/render.py)" in f),
    ("Fuseki client (browl/fuseki.py, httpx)", lambda f: "(browl/fuseki.py)" in f or "(httpcore2/" in f),
    ("parsing Fuseki's results (browl/rdf.py)", lambda f: "(browl/rdf.py)" in f),
    ("Jinja rendering", lambda f: "(jinja2/" in f or ".html)" in f or "(markupsafe/" in f),
    ("SQLite on the loop (browl/derived.py)", lambda f: "(browl/derived.py)" in f),
    ("logging (access log)", lambda f: "(logging/" in f),
    ("browl's page code (handlers, models)", lambda f: "(browl/" in f and not f.startswith(("__call__ ", "SiteGate"))),
    ("HTTP server (uvicorn, h11)", lambda f: "(uvicorn/" in f or "(h11/" in f),
    ("framework (starlette, fastapi, middleware)", lambda f: "(starlette/" in f or "(fastapi/" in f or "(browl/" in f),
]


def stage(frames: tuple[str, ...]) -> str:
    for name, match in STAGES:
        if any(match(f) for f in frames):
            return name
    return "asyncio and other"


def summarise(stacks: Counter[tuple[str, ...]], rate: int, seconds: float, top: int) -> None:
    total = sum(stacks.values())
    cores = lambda n: f"{n / rate / seconds:.2f}"  # noqa: E731
    pct = lambda n, of: f"{100 * n / of:5.1f}%"  # noqa: E731
    by_role: Counter[tuple[str, str]] = Counter()
    for stack, n in stacks.items():
        by_role[stack[:2]] += n
    print(f"{total} samples, {cores(total)} cores over {seconds} s at {rate} Hz")
    for (proc, thread), n in by_role.most_common():
        print(f"  {cores(n)} cores  {pct(n, total)}  {proc} / {thread}")
    loop = {s[2:]: n for s, n in stacks.items() if s[1] == "MainThread (event loop)"}
    n_loop = sum(loop.values())
    if not n_loop:
        return
    stages: Counter[str] = Counter()
    for frames, n in loop.items():
        stages[stage(frames)] += n
    busy = n_loop - stages[STAGES[0][0]]
    print(f"\nEvent loop, by stage: % of its {n_loop} samples, then of the {busy} not waiting in select:")
    for name, n in stages.most_common():
        print(f"  {pct(n, n_loop)}  {pct(n, busy) if name != STAGES[0][0] else '      '}  {name}")
    inclusive: Counter[str] = Counter()
    own: Counter[str] = Counter()
    for frames, n in loop.items():
        for f in set(frames):
            inclusive[f] += n
        if frames:
            own[frames[-1]] += n
    print(f"\nEvent loop, inclusive (% of its {n_loop} samples):")
    for f, n in inclusive.most_common(top):
        print(f"  {pct(n, n_loop)}  {f}")
    print(f"\nEvent loop, self (% of its {n_loop} samples):")
    for f, n in own.most_common(top):
        print(f"  {pct(n, n_loop)}  {f}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("profiles", nargs="+", type=Path)
    parser.add_argument("--rate", type=int, default=100)
    parser.add_argument("--seconds", type=float, default=56)
    parser.add_argument("--top", type=int, default=40)
    args = parser.parse_args()
    for raw in args.profiles:
        raw = raw if raw.is_absolute() else HERE / raw
        stacks = fold(raw)
        folded = raw.with_suffix(".folded")
        folded.write_text("".join(f"{';'.join(s)} {n}\n" for s, n in sorted(stacks.items())))
        svg(folded, HERE / "flame" / f"{raw.stem}.svg", f"browl, {raw.stem}: py-spy, one core a container")
        print(f"\n=== {raw.stem}")
        summarise(stacks, args.rate, args.seconds, args.top)


if __name__ == "__main__":
    main()
