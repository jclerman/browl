"""Time autocomplete, Advanced search and entity pages on a running browl, as docs/BENCHMARKS.md describes.

Usage: `poetry run python -m scripts.benchmark_tools.benchmark_queries BASE_URL [OUT.json]`, e.g.
`http://localhost:8000`, once a load and its Usage table's build have finished; `run` does both. One client sends the
requests in sequence, timing each whole response, over a new connection each, as a browser's first view would. The
queries and pages come from a fixed seed, so runs on the same ontology are comparable. The first run after a load reads
the derived database from disk; a second run on the same pages is faster.
"""

import html
import itertools
import json
import random
import re
import statistics
import sys
import time
import urllib.request
from pathlib import Path

SEED = 266
LETTERS = "aeiorstnlcd"
ALPHABET = "abcdefghijklmnopqrstuvwxyz"
PAGES = 400
DEFAULTS = "sub_property_values=true"  # as the site's search box sends
HREF = re.compile(r'href="([^"]+)"')


def fetch(base: str, path: str) -> tuple[float, str]:
    """Return a GET's time in milliseconds, and its body; fail on any status but 200."""
    start = time.perf_counter()
    with urllib.request.urlopen(base + path, timeout=120) as response:
        body = response.read().decode()
        status = response.status
    if status != 200:
        raise RuntimeError(f"{path}: HTTP {status}")
    return (time.perf_counter() - start) * 1000, body


def summary(times: list[float]) -> dict[str, float]:
    """Return how many times there are, and their median, 95th percentile (nearest rank) and maximum."""
    ordered = sorted(times)
    return {
        "n": len(ordered),
        "p50": statistics.median(ordered),
        "p95": ordered[min(len(ordered) - 1, round(0.95 * (len(ordered) - 1)))],
        "max": ordered[-1],
    }


def entity_pages(base: str, rng: random.Random) -> list[str]:
    """Return up to `PAGES` entity pages, chosen at random from Advanced search results.

    The candidates are the pages linked from the first three pages of results for 20 single letters.
    """
    links: set[str] = set()
    for letter in rng.sample(ALPHABET, 20):
        for page in (1, 2, 3):
            _, body = fetch(base, f"/_browl/search?q={letter}&{DEFAULTS}&page={page}")
            for href in map(html.unescape, HREF.findall(body)):
                if href.startswith("/") and not href.startswith("/_browl") and "?" not in href:
                    links.add(href)
    return rng.sample(sorted(links), min(PAGES, len(links)))


def timed(base: str, paths: list[str]) -> dict[str, float]:
    """Fetch the paths in turn; return the `summary` of their times, and when the first started and the last ended."""
    start = time.time()
    times = [fetch(base, path)[0] for path in paths]
    return {**summary(times), "start": start, "end": time.time()}


def measure(base: str) -> dict[str, dict[str, float]]:
    """Run the three benchmarks against `base`, and return the results of each."""
    rng = random.Random(SEED)
    two = ["".join(pair) for pair in itertools.product(LETTERS, repeat=2)]
    three = ["".join(rng.choice(ALPHABET) for _ in range(3)) for _ in range(300)]
    # Starts the app's connections, so the first query isn't charged.
    fetch(base, f"/_browl/search?suggest=1&q=aa&{DEFAULTS}")
    return {
        "autocomplete": timed(base, [f"/_browl/search?suggest=1&q={q}&{DEFAULTS}" for q in two + three]),
        "advanced_search": timed(base, [f"/_browl/search?q={q}&{DEFAULTS}" for q in two]),
        "entity_pages": timed(base, entity_pages(base, rng)),
    }


def main(base: str, out: Path | None) -> None:
    """Run the benchmarks against `base`, print a line for each, and write the results to `out` if given."""
    results = measure(base)
    for name, result in results.items():
        times = " / ".join(f"{result[key]:.0f}" for key in ("p50", "p95", "max"))
        print(f"{name:16} n={result['n']:.0f}  p50 / p95 / max: {times} ms")
    if out:
        out.write_text(json.dumps(results, indent=2) + "\n")


if __name__ == "__main__":
    main(sys.argv[1].rstrip("/"), Path(sys.argv[2]) if len(sys.argv) > 2 else None)
