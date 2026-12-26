"""Page times during pre-caching, by hook and by what the hook was doing (run.sh), to see where they slow down.

Usage: python research/P-86/hooks.py <label> ...
"""

import bisect
import itertools
import json
import re
import sys
from pathlib import Path

from summary import percentiles

for label in sys.argv[1:]:
    out = Path(__file__).parent / "data" / label
    samples = [json.loads(line) for line in Path(f"{out}.samples.jsonl").read_text().splitlines()]
    times = [s["t"] for s in samples]
    first = next(s["job"]["generation"] for s in samples if s["job"])
    steps: dict[str, list[float]] = {}
    seconds: dict[str, float] = {}
    names = []
    for sample in samples:
        job = sample["job"]
        name = names[-1] if names and not job else "none"
        if job and job["generation"] != first and job["stage"] == "pre-caching" and job["detail"]:
            hook = re.match(r"Hook (\d+) of \d+, (\w+)", job["detail"])
            doing = re.search(r"writing tables|receiving query results|waiting for query results", job["detail"])
            name = f"{hook[1]:>2} {hook[2]}: {doing[0] if doing else '-'}" if hook else job["detail"]
        elif job and job["generation"] != first and job["finished_at"]:
            name = (
                "ready: Usage table"
                if not any(k == f"usages/{job['generation']}.sqlite3" for k in sample["disk"])
                else "ready: idle"
            )
        names.append(name)
    for name, (start, end) in zip(names, itertools.pairwise(times), strict=False):
        seconds[name] = seconds.get(name, 0) + end - start
    for line in Path(f"{out}.requests.jsonl").read_text().splitlines():
        request = json.loads(line)
        if request["status"] == 200:
            steps.setdefault(names[max(0, bisect.bisect(times, request["t"]) - 1)], []).append(request["ms"])
    print(f"== {label}: step, seconds, pages, median / p95 / max ms, over 1 s")
    for name, ms in steps.items():
        print(f"  {name:48} {seconds[name]:5.0f} s {len(ms):5}  {percentiles(ms)}  {sum(m > 1000 for m in ms)}")
