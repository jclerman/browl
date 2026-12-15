"""Summarize S-5b's raw data in research/S-5/data/ as Markdown tables (p50 / p95 / max, in ms unless named).

Usage: python3 research/S-5/s5b_summary.py [onto ...]   # default: every ontology with data

Reads s5b-<tool>-<onto>-{pages.jsonl,server.jsonl,search.jsonl,background.jsonl,load*.json,use-mem.tsv,...}.
"""

import json
import statistics
import subprocess
import sys
import textwrap
from collections import defaultdict
from pathlib import Path

DATA = Path(__file__).parent / "data"
TOOLS = ("browl", "ols4")
LABELS = ("cold", "warm", "cold-load", "warm-load")
SLOW_MS = 10_000  # pagetimes.py's timeout: a mark later than this, or never shown, is counted apart, not in the stats


def stats(v: list[float]) -> str:
    """p50 / p95 / max, the p95 by nearest rank as scripts/benchmark_queries.py has it."""
    if not v:
        return "—"
    o = sorted(v)
    p95 = o[min(len(o) - 1, round(0.95 * (len(o) - 1)))]
    return f"{statistics.median(o):.0f} / {p95:.0f} / {o[-1]:.0f}"


def wrap(text: str) -> str:
    """Wrap a paragraph or list item at 120 characters, as markdownlint wants."""
    return textwrap.fill(text, 120, subsequent_indent="  " if text.startswith("- ") else "", break_on_hyphens=False)


def jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()] if path.exists() else []


def pages(onto: str) -> None:
    print(f"\n#### Browser page timings, {onto}\n")
    print(
        "| Tool | Pass | Overview ready | Usage ready, direct | Usage swap | Overview + swap | Tree ready |"
        " Usage count shown | Pages | Slow |"
    )
    print("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    slow_pages: dict[str, set[str]] = defaultdict(set)
    for tool in TOOLS:
        rows = jsonl(DATA / f"s5b-{tool}-{onto}-pages.jsonl")
        for label in LABELS:
            m: dict[str, list[float]] = defaultdict(list)
            n = slow = 0
            for r in rows:
                if r["label"] != label:
                    continue
                n += 1
                late = [k for k, v in r["marks"].items() if k != "swap" and v > SLOW_MS]
                if r["missing"] or late:
                    slow += 1
                    slow_pages[tool].add(f"{r['iri'].rsplit('/', 1)[-1]} ({', '.join(r['missing'] + late)})")
                marks = {k: v for k, v in r["marks"].items() if v <= SLOW_MS}
                if r["kind"] == "overview":
                    for k in ("overview", "tree", "count", "swap"):
                        if k in marks:
                            m[k].append(marks[k])
                    if tool == "ols4" and "usage" in marks:
                        m["usage"].append(marks["usage"])
                    if "swap" in marks and "overview" in marks:
                        m["overview+swap"].append(marks["overview"] + marks["swap"])
                elif "usage" in marks:
                    m["usage"].append(marks["usage"])
            if n:
                cells = [stats(m[k]) for k in ("overview", "usage", "swap", "overview+swap", "tree", "count")]
                print(f"| {tool} | {label} | " + " | ".join(cells) + f" | {n} | {slow} |")
    if not slow_pages:
        print("\nSlow: no page had a mark later than 10 s or never shown.")
        return
    print("\nSlow: pages with a mark later than 10 s or never shown, left out of that mark's figures. They were:\n")
    for tool, names in slow_pages.items():
        print(wrap(f"- {tool}: " + "; ".join(f"`{n}`" for n in sorted(names))))


def shown(onto: str) -> None:
    rows = jsonl(DATA / f"s5b-browl-{onto}-pages.jsonl")
    lines = [r["info"]["usage_lines"] for r in rows if r["kind"] == "usage" and "usage_lines" in r["info"]]
    rows = jsonl(DATA / f"s5b-ols4-{onto}-pages.jsonl")
    related = [r["info"]["related_from"] for r in rows if "related_from" in r["info"]]
    pages_ = [r["info"]["related_from_pages"] for r in rows if "related_from_pages" in r["info"]]
    text = f"Usage content shown when ready, {onto}: "
    if lines:
        text += (
            f"browl, axioms on the Usage tab's first page: median {statistics.median(lines):.0f}, max {max(lines)}; "
        )
    if related:
        text += (
            f"OLS4, Related from entities: median {statistics.median(related):.0f}, max {max(related)}, "
            f"over up to {max(pages_)} API pages"
        )
    print("\n" + wrap(text))


def server(onto: str) -> None:
    print(f"\n#### Server times, {onto} (one client; page = all its requests)\n")
    print("| Tool | Pass | Page | Calls (p50 / p95 / max) |")
    print("| --- | --- | --- | --- |")
    for tool in TOOLS:
        for r in jsonl(DATA / f"s5b-{tool}-{onto}-server.jsonl"):
            p = r["page_ms"]
            calls = "; ".join(f"{k} {v['p50']:.0f} / {v['p95']:.0f} / {v['max']:.0f}" for k, v in r["call_ms"].items())
            print(f"| {tool} | {r['label']} | {p['p50']:.0f} / {p['p95']:.0f} / {p['max']:.0f} | {calls} |")


def search(onto: str) -> None:
    print(f"\n#### Search, {onto} (first run after a cold start, then again)\n")
    print("| Tool | Run | Autocomplete, 421 | Autocomplete, 300 three-letter | Full search, 121 |")
    print("| --- | --- | --- | --- | --- |")
    for tool in TOOLS:
        for i, r in enumerate(jsonl(DATA / f"s5b-{tool}-{onto}-search.jsonl")):
            cells = [
                f"{r[k]['p50']:.0f} / {r[k]['p95']:.0f} / {r[k]['max']:.0f}"
                for k in ("autocomplete", "autocomplete_3_letters", "full_search")
            ]
            print(f"| {tool} | {('cold', 'warm')[i] if i < 2 else i} | " + " | ".join(cells) + " |")


def background(onto: str) -> None:
    print(f"\n#### Background load, {onto} (16 clients, during each pass under load)\n")
    print("| Tool | Pages/s | Page p50 / p95 / max |")
    print("| --- | --- | --- |")
    for tool in TOOLS:
        for r in jsonl(DATA / f"s5b-{tool}-{onto}-background.jsonl"):
            print(
                f"| {tool} | {r['pages_per_s']} | {r['page_ms_p50']:.0f} / {r['page_ms_p95']:.0f} /"
                f" {r['page_ms_max']:.0f} |"
            )


def sweep(onto: str) -> None:
    print(f"\n#### Client-count sweep, {onto} (whole pages, 30 s a level, nothing else running)\n")
    print("| Tool | Clients | Pages/s | Page p50 / p95 / max | Errors | Requests by status | PostgreSQL refusals |")
    print("| --- | --- | --- | --- | --- | --- | --- |")
    for tool in TOOLS:
        for r in jsonl(DATA / f"s5b-{tool}-{onto}-sweep.jsonl"):
            p = r["page_ms"]
            times = f"{p['p50']:.0f} / {p['p95']:.0f} / {p['max']:.0f}"
            print(
                f"| {tool} | {r['concurrency']} | {r['pages_per_s']} | {times} |"
                f" {r['errors']} | {r['statuses']} | {r.get('pg_too_many_clients', '—')} |"
            )


def memory(onto: str) -> None:
    print(f"\n#### Memory, {onto} (MiB: docker stats median / max; anonymous median / max)\n")
    print("| Tool | File | Phase | Container | docker stats | Anonymous |")
    print("| --- | --- | --- | --- | --- | --- |")
    for tool in TOOLS:
        for name in ("mem", "mem2", "load-mem", "idle-mem", "use-mem", "sweep-mem"):
            path = DATA / f"s5b-{tool}-{onto}-{name}.tsv"
            if not path.exists():
                continue
            out = subprocess.run(
                [sys.executable, str(Path(__file__).parent / "memsummary.py"), str(path)],
                capture_output=True,
                text=True,
                check=True,
            ).stdout
            for r in map(json.loads, out.splitlines()):
                if tool == "ols4" and name == "load-mem" and r["container"] != "total":
                    continue  # the dataload's step containers, one each
                anon = f"{r['anon_mib_median']} / {r['anon_mib_max']}" if "anon_mib_median" in r else "—"
                print(
                    f"| {tool} | {name} | {r['phase']} | {r['container']} | {r['mib_median']} / {r['mib_max']} |"
                    f" {anon} |"
                )


def loads(onto: str) -> None:
    print(f"\n#### Loads, {onto} (s)\n")
    print("| File | Job or dataload | Stages | Serving after | Usage table after serving | Disk (MB) |")
    print("| --- | --- | --- | --- | --- | --- |")
    for path in sorted(DATA.glob(f"s5b-browl-{onto}-load*.json")):
        r = json.loads(path.read_text())
        stages = ", ".join(f"{k} {v}" for k, v in r["stage_s"].items())
        disk = ", ".join(f"{k} {v}" for k, v in r["disk_mb"].items())
        print(
            f"| `{path.name}` | {r['job_s']} | {stages} | {r['upload_to_serving_s']} | {r['usage_table_build_s']} |"
            f" {disk} |"
        )
    serve = DATA / f"s5b-ols4-{onto}-serve.json"
    up = json.loads(serve.read_text())["up_to_serving_s"] if serve.exists() else "—"
    for path in sorted(DATA.glob(f"*s5b-ols4-{onto}-load.json")):
        r = json.loads(path.read_text())
        print(
            f"| `{path.name}` | {r['dataload_s']} | see `-trace.tsv` | `compose up` + {up} | — |"
            f" PostgreSQL {r['postgres_mb']}, text tagger {r['text_tagger_gz_mb']}, work {r['work_dir_mb']} |"
        )


def main() -> None:
    ontos = sys.argv[1:] or sorted({p.name.split("-")[2] for p in DATA.glob("s5b-*-pages.jsonl")})
    for onto in ontos:
        print(f"\n### {onto}")
        loads(onto)
        pages(onto)
        shown(onto)
        server(onto)
        search(onto)
        background(onto)
        sweep(onto)
        memory(onto)


if __name__ == "__main__":
    main()
