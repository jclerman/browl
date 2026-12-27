"""Print the README's table of page times: runs pooled, by phase and kind, as Markdown.

Usage: python research/P-86/pages.py <label>[,<label>...] ...
"""

import json
import sys
from pathlib import Path

from summary import percentiles

DATA = Path(__file__).parent / "data"
KINDS = ("all", "overview", "usage", "tree", "suggest", "search")


def phased(label: str) -> list[tuple[str, str, float]]:
    """Return a run's answered requests: phase, kind, milliseconds."""
    samples = [json.loads(line) for line in Path(f"{DATA / label}.samples.jsonl").read_text().splitlines()]
    first = samples[0]["job"]["generation"]
    marks: list[tuple[float, str]] = []
    for sample in samples:
        job = sample["job"]
        if job is None:
            continue
        if job["generation"] == first:
            name = "No load"
        elif not job["finished_at"]:
            stage = job["stage"]
            name = "Uploading, imports" if stage in ("uploading", "imports", "reasoning") else stage.capitalize()
            if "owner_map" in (job["detail"] or ""):
                name = "… its owner-map hook"
        elif f"usages/{job['generation']}.sqlite3" not in sample["disk"]:
            name = "Building the Usage table"
        else:
            name = "All done"
        if not marks or marks[-1][1] != name:
            marks.append((sample["t"], name))
    found = []
    for line in Path(f"{DATA / label}.requests.jsonl").read_text().splitlines():
        request = json.loads(line)
        if request["status"] == 200:
            name = next((name for start, name in reversed(marks) if start <= request["t"]), marks[0][1])
            found.append((name, request["kind"], request["ms"]))
            if name.startswith("…"):  # part of pre-caching
                found.append(("Pre-caching", request["kind"], request["ms"]))
    return found


for labels in sys.argv[1:]:
    requests = [each for label in labels.split(",") for each in phased(label)]
    print(f"\n{labels}\n\n| Phase | Pages | All | Entity | Usage tab | Tree | Autocomplete | Search |\n|{' --- |' * 8}")
    order = ("No load", "Uploading, imports", "Loading", "Pre-caching", "… its owner-map hook",
             "Building the Usage table", "All done")  # fmt: skip
    for phase in order:
        cells = []
        for kind in KINDS:
            ms = [each[2] for each in requests if each[0] == phase and kind in ("all", each[1])]
            cells.append(" / ".join(f"{int(float(v)):,}" for v in percentiles(ms).split("/")) if ms else "–")
        count = sum(each[0] == phase for each in requests)
        if count:
            print(f"| {phase} | {count:,} | {' | '.join(cells)} |")
