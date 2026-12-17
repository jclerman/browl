"""Summarize P-21's results as the README's Markdown tables: miss costs and sizes (sweep), throughput (load), and hit
rates and time saved (simulation). Give any of the files; each section is printed only for the files given.

Phase 2: `--by-config` adds a table of each (ranking, cache size, clients) point over its repeats (median and range),
with the page cache's measured hit rate beside the simulation's (`--sim`), and `--procs` the per-process CPU (procs.py).

Usage (on the host): poetry run python research/P-21/summarize.py [--sweep S.jsonl] [--load L.jsonl ...] [--sim M.jsonl]
    [--label LABEL] [--by-config] [--procs P.jsonl]
"""

import argparse
import json
import statistics
import sys
import tracemalloc
from collections import OrderedDict, defaultdict
from pathlib import Path

from scipy.stats import spearmanr

sys.path.insert(0, str(Path(__file__).parent))
from workload import OVERVIEW_SHARE


def lines(path: Path, label: str | None) -> list[dict]:
    rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    return [r for r in rows if label is None or r.get("label") in (label, None)]


def pct(values: list[float], q: float) -> float:
    o = sorted(values)
    return o[min(len(o) - 1, round(q * (len(o) - 1)))]


def table(header: list[str], rows: list[list]) -> str:
    out = ["| " + " | ".join(header) + " |", "| " + " | ".join("---" for _ in header) + " |"]
    out += ["| " + " | ".join(str(c) for c in row) + " |" for row in rows]
    return "\n".join(out)


def entry_overhead() -> float:
    """Bytes per entry an LRU of rendered pages takes besides the page: OrderedDict's entry and a key like §2.10's
    (generation, page, tab, panel only), measured with tracemalloc over 10,000 entries."""
    tracemalloc.start()
    before = tracemalloc.get_traced_memory()[0]
    cache: OrderedDict = OrderedDict()
    for i in range(10_000):
        cache[(1, f"/purl.obolibrary.org/obo/UBERON_{i:07d}", "overview", False)] = None
    used = tracemalloc.get_traced_memory()[0] - before
    tracemalloc.stop()
    return used / len(cache)


def sweep_section(rows: list[dict]) -> None:
    rows = [r for r in rows if r.get("mode") == "sweep"]
    pages = [r for r in rows if r["group"] in ("top", "sample")]
    bad = [r for r in pages if r["status"] != 200]
    print(f"### Miss cost (sweep)\n\n{len(pages)} pages, {len(bad)} not 200.\n")
    out = []
    for group in ("sample", "top"):
        for kind in ("overview", "usage"):
            ms = [r["ms"] for r in pages if r["group"] == group and r["kind"] == kind]
            usages = [r["usages"] for r in pages if r["group"] == group and r["kind"] == kind]
            rho = spearmanr(usages, ms).statistic
            out.append(
                [
                    group,
                    kind,
                    len(ms),
                    f"{statistics.fmean(ms):.1f}",
                    f"{statistics.median(ms):.1f}",
                    f"{pct(ms, 0.95):.1f}",
                    f"{max(ms):.1f}",
                    f"{rho:.2f}",
                ]
            )
    print(table(["entities", "page", "n", "mean ms", "p50 ms", "p95 ms", "max ms", "Spearman rho with usages"], out))
    probes = []
    for kind in ("not-found", "health"):
        ms = [r["ms"] for r in rows if r["group"] == "probe" and r["kind"] == kind]
        if ms:
            probes.append(
                [kind, len(ms), f"{statistics.fmean(ms):.2f}", f"{statistics.median(ms):.2f}", f"{pct(ms, 0.95):.2f}"]
            )
    print("\n" + table(["probe", "n", "mean ms", "p50 ms", "p95 ms"], probes))

    print("\n### Sizes\n")
    overhead = entry_overhead()
    out = []
    for group in ("sample", "top"):
        for kind in ("overview", "usage"):
            sel = [r for r in pages if r["group"] == group and r["kind"] == kind]
            b = [r["bytes"] for r in sel]
            s = [r["str_size"] for r in sel]
            wide = sum(r["max_char"] > 255 for r in sel) / len(sel)
            out.append(
                [
                    group,
                    kind,
                    f"{statistics.fmean(b) / 1024:.1f}",
                    f"{pct(b, 0.95) / 1024:.1f}",
                    f"{max(b) / 1024:.1f}",
                    f"{statistics.fmean(s) / 1024:.1f}",
                    f"{pct(s, 0.95) / 1024:.1f}",
                    f"{wide:.0%}",
                ]
            )
    print(
        table(
            [
                "entities",
                "page",
                "mean KiB",
                "p95 KiB",
                "max KiB",
                "mean as str KiB",
                "p95 as str KiB",
                "str 2 bytes/char",
            ],
            out,
        )
    )
    print(f"\nEntry overhead (key and OrderedDict entry, tracemalloc): {overhead:.0f} bytes.\n")

    def mix(group: str, field: str, stat) -> float:
        by_kind = {
            k: [r[field] for r in pages if r["group"] == group and r["kind"] == k] for k in ("overview", "usage")
        }
        return OVERVIEW_SHARE * stat(by_kind["overview"]) + (1 - OVERVIEW_SHARE) * stat(by_kind["usage"])

    out = []
    for group in ("sample", "top"):
        for field, form in (("str_size", "str"), ("bytes_size", "bytes")):
            mean = mix(group, field, statistics.fmean) + overhead
            p95 = mix(group, field, lambda v: pct(v, 0.95)) + overhead
            out.append([group, form] + [f"{n * mean / 2**20:.1f} ({n * p95 / 2**20:.1f})" for n in (100, 1000, 10000)])
    print(table(["pages like", "stored as", "100 entries MiB", "1,000 entries MiB", "10,000 entries MiB"], out))
    print("\n(Mean-sized pages, 80% Overview and 20% Usage; in parentheses, every page at its kind's p95.)")


def load_section(paths: list[Path], label: str | None) -> None:
    rows = [r for p in paths for r in lines(p, label) if r.get("mode") == "load"]
    stats: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for p in paths:
        stats_file = p.with_name(p.name.removesuffix(".jsonl") + ".stats.tsv")
        if stats_file.exists():
            for line in stats_file.read_text().splitlines():
                t, name, cpu, *_ = line.split("\t")
                stats[name].append((float(t), float(cpu.rstrip("%"))))

    def cpu(name: str, r: dict) -> str:
        v = [c for t, c in stats.get(name, []) if r["start"] + 2 <= t <= r["end"]]
        return f"{statistics.fmean(v):.0f}" if v else ""

    print("\n### Throughput\n")
    out = []
    for r in rows:
        what = r["fixed"] or f"{r['ranking']} a={r['alpha']}"
        out.append(
            [
                r.get("label", ""),
                r.get("cache_size") if r.get("cache_size") is not None else "",
                what,
                r["clients"],
                r["pages_per_s"],
                r["ms"].get("p50", ""),
                r["ms"].get("p95", ""),
                r["ms"].get("p99", ""),
                r["errors"],
                f"{r['generator_cpu'] * 100:.0f}",
                cpu("browl-p21-app-1", r),
                cpu("browl-p21-fuseki-1", r),
                f"{r['cache']['hit_rate']:.1%}" if (r.get("cache") or {}).get("hit_rate") is not None else "",
            ]
        )
    print(
        table(
            [
                "label",
                "cache",
                "workload",
                "clients",
                "pages/s",
                "p50 ms",
                "p95 ms",
                "p99 ms",
                "errors",
                "generator CPU %",
                "app CPU %",
                "Fuseki CPU %",
                "hit rate",
            ],
            out,
        )
    )


def simulated_hit_rates(path: Path | None) -> dict[tuple[float, int], float]:
    """The simulation's hit rate by (alpha, size), for Uberon's N (the first line's `entities`)."""
    if path is None:
        return {}
    rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    n = rows[0]["entities"]
    return {(r["alpha"], r["size"]): r["hit_rate"] for r in rows[1:] if r["n"] == n}


def by_config_section(paths: list[Path], label_prefix: str, sim: Path | None) -> None:
    """Each (ranking, cache size, clients) point over its repeats: median and range of pages/s, median latencies,
    measured hit rate and the simulation's."""
    rows = [
        r
        for p in paths
        for r in lines(p, None)
        if r.get("mode") == "load" and not r["fixed"] and str(r.get("label", "")).startswith(label_prefix)
    ]
    simulated = simulated_hit_rates(sim)
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for r in rows:
        groups[r["ranking"], r["cache_size"], r["clients"]].append(r)
    print(f"\n### Throughput by configuration (labels {label_prefix}*: median over repeats, range in brackets)\n")
    out = []
    for (ranking, size, clients), rs in sorted(groups.items(), key=lambda kv: (kv[0][0] != "usage", kv[0][1:])):
        pps = [r["pages_per_s"] for r in rs]
        rates = [r["cache"]["hit_rate"] for r in rs if r.get("cache") and r["cache"]["hit_rate"] is not None]
        sim_rate = simulated.get((rs[0]["alpha"], size))
        out.append(
            [
                ranking,
                f"{size:,}",
                clients,
                len(rs),
                f"{statistics.median(pps):.0f} [{min(pps):.0f}–{max(pps):.0f}]",
                f"{statistics.median(r['ms']['p50'] for r in rs):.1f}",
                f"{statistics.median(r['ms']['p95'] for r in rs):.1f}",
                sum(r["errors"] for r in rs),
                f"{statistics.median(rates):.1%} [{min(rates):.1%}–{max(rates):.1%}]" if rates and size else "",
                f"{sim_rate:.1%}" if sim_rate is not None and size else "",
            ]
        )
    print(
        table(
            [
                "ranking",
                "cache",
                "clients",
                "runs",
                "pages/s",
                "p50 ms",
                "p95 ms",
                "errors",
                "measured hit rate",
                "simulated",
            ],
            out,
        )
    )


def procs_section(path: Path) -> None:
    """Per-process CPU (% of one core) and RSS from procs.py's lines, by role."""
    print("\n### Per-process CPU and memory\n")
    out = []
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        r = json.loads(line)
        by_role: dict[str, list[dict]] = defaultdict(list)
        for p in r["procs"]:
            by_role[p["role"]].append(p)
        workers = by_role.get("render worker", [])
        out.append(
            [
                r["label"],
                r["seconds"],
                "/".join(str(p["cpu_pct"]) for p in by_role.get("uvicorn", [])),
                "/".join(str(p["cpu_pct"]) for p in workers),
                "/".join(str(p["cpu_pct"]) for p in by_role.get("fuseki", [])),
                "/".join(str(p["rss_mib"]) for p in by_role.get("uvicorn", [])),
            ]
        )
    print(table(["label", "window s", "uvicorn CPU %", "render workers CPU %", "Fuseki CPU %", "uvicorn RSS MiB"], out))


def sim_section(path: Path) -> None:
    rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    head, rows = rows[0], rows[1:]
    ns = sorted({r["n"] for r in rows})
    alphas = sorted({r["alpha"] for r in rows})
    sizes = sorted({r["size"] for r in rows})
    by = {(r["n"], r["alpha"], r["size"]): r for r in rows}
    print("\n### Hit rate (simulated LRU; Che's approximation in parentheses)\n")
    header = ["cache size"] + [f"N={n:,} a={a}" for n in ns for a in alphas]
    out = [
        [f"{s:,}"] + [f"{by[n, a, s]['hit_rate']:.1%} ({by[n, a, s]['che_hit_rate']:.1%})" for n in ns for a in alphas]
        for s in sizes
    ]
    print(table(header, out))
    n = head["entities"]
    print(f"\nMean miss cost per request with no cache, ms (sweep's costs, N={n:,}):\n")
    no_cache = head["cost_model"]["mean_miss_ms_per_request"]
    print(
        table(["alpha", "usage ranking", "random ranking"], [[a, v["usage"], v["random"]] for a, v in no_cache.items()])
    )
    provisional = ", provisional" if head.get("hit_ms_provisional", True) else ", measured"
    print(f"\n### Expected time saved per request, ms (N={n:,}; hit cost {head['hit_ms']} ms{provisional})\n")
    header = ["cache size"] + [f"{rk} a={a}" for rk in ("usage", "random") for a in alphas]
    out = [
        [f"{s:,}"] + [f"{by[n, a, s]['saved_ms_per_request'][rk]:.2f}" for rk in ("usage", "random") for a in alphas]
        for s in sizes
    ]
    print(table(header, out))
    header = ["cache size"] + [f"usage a={a}" for a in alphas]
    out = [[f"{s:,}"] + [str(by[n, a, s]["mean_miss_ms_of_hits"]["usage"]) for a in alphas] for s in sizes if s]
    print("\nMean miss cost of the pages hit, ms (usage ranking):\n")
    print(table(header, out))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sweep", type=Path)
    parser.add_argument("--load", type=Path, action="append", default=[])
    parser.add_argument("--sim", type=Path)
    parser.add_argument("--label", default=None)
    parser.add_argument("--by-config", action="store_true", help="the load points over repeats (labels --label*)")
    parser.add_argument("--procs", type=Path, help="procs.py's JSONL")
    args = parser.parse_args()
    if args.sweep:
        sweep_section(lines(args.sweep, args.label))
    if args.load and args.by_config:
        by_config_section(args.load, args.label or "", args.sim)
    elif args.load:
        load_section(args.load, args.label)
    if args.procs:
        procs_section(args.procs)
    if args.sim:
        sim_section(args.sim)


if __name__ == "__main__":
    main()
