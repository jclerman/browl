"""Time autocomplete and full search on browl or OLS4, with docs/BENCHMARKS.md's queries (S-5b).

The queries are `scripts/benchmark_queries.py`'s, from its seed: autocomplete for every two-letter string over
`aeiorstnlcd` (121) and 300 random three-letter strings; full search for the 121 two-letter strings. One client sends
them in sequence, over a new connection each, timing each whole response, as that script does.

- browl: the suggestions fragment, `/_browl/search?suggest=1&q=…`, and the results page, `/_browl/search?q=…`.
- OLS4: the API calls its frontend makes from an ontology's search box (frontend at 972777b, `SearchBox.tsx`,
  `searchSlice.ts`): autocomplete is `entities?search=…&size=5&…&ontologyId=…`, and the results page's call is
  `entities?search=…&size=10&page=0&facetFields=ontologyId+type&ontologyId=…`. OLS4 renders both in the browser, so
  these are its server times only. Its search box asks for suggestions only from 3 characters, after a 300 ms pause.

Usage (from the repo root, the stack running):
    poetry run python research/S-5/searchtimes.py browl|ols4 <onto> <out.jsonl>
"""

import itertools
import json
import random
import sys
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from benchmark_queries import ALPHABET, LETTERS, SEED, fetch, summary

BROWL = "http://localhost:8001"
OLS4 = "http://localhost:8080"


def queries() -> tuple[list[str], list[str]]:
    """Return the two-letter and three-letter queries, as scripts/benchmark_queries.py makes them."""
    rng = random.Random(SEED)
    two = ["".join(pair) for pair in itertools.product(LETTERS, repeat=2)]
    three = ["".join(rng.choice(ALPHABET) for _ in range(3)) for _ in range(300)]
    return two, three


def main(tool: str, onto: str, out: Path) -> None:
    if tool == "browl":
        base = BROWL
        suggest = "/_browl/search?suggest=1&q={}"
        full = "/_browl/search?q={}"
    else:
        base = OLS4
        suggest = (
            "/api/v2/entities?search={}&size=5&lang=en&exactMatch=false&includeObsoleteEntities=false"
            f"&includeTotal=false&ontologyId={onto}"
        )
        full = f"/api/v2/entities?search={{}}&size=10&page=0&facetFields=ontologyId+type&ontologyId={onto}"
    two, three = queries()
    fetch(base, suggest.format("aa"))  # as benchmark_queries.py: the first query isn't charged for start-up
    times = [fetch(base, suggest.format(quote(q)))[0] for q in two + three]
    results = {
        "tool": tool,
        "onto": onto,
        "autocomplete": summary(times),
        # OLS4's search box sends only these (3 characters or more)
        "autocomplete_3_letters": summary(times[len(two) :]),
        "full_search": summary([fetch(base, full.format(quote(q)))[0] for q in two]),
    }
    print(json.dumps(results))
    with out.open("a") as f:
        f.write(json.dumps(results) + "\n")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], Path(sys.argv[3]))
