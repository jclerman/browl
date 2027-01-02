"""Time searches in any order on a derived database (research/P-94/README.md).

Usage: python research/P-94/bench.py DERIVED_DB

The database needs its search index (`browl.search.fill_index`). Each query is run three times as the JSON API runs it,
counted to `MAX_COUNT`, over the properties searched by default. The queries are fixed ones, and the most common words
of a sample of the labels, which are the slowest. It stops starting queries after 50 s.
"""

import sqlite3
import statistics
import sys
import time
from collections import Counter
from contextlib import closing

from browl.search import MAX_CHUNKS, MAX_COUNT, SearchQuery, chunks, search

QUERIES = [
    "lung lobe",
    "sapiens homo",
    "virus influenza a",
    "virus bacterium",
    "sp. bacterium",
    "of a",
    "sp.",
    "zzz yyy",
]
LABEL = "http://www.w3.org/2000/01/rdf-schema#label"
BUDGET = 50
SAMPLE = 50_000


def common_words(connection: sqlite3.Connection) -> list[str]:
    """Return the most common words of a sample of the labels, spread over the table, most common first."""
    (last,) = connection.execute("SELECT max(rowid) FROM annotation_value").fetchone()
    step = max(1, last // SAMPLE)
    words: Counter[str] = Counter()
    rows = connection.execute(
        "WITH RECURSIVE n (i) AS (SELECT 1 UNION ALL SELECT i + ? FROM n WHERE i + ? <= ?)"
        " SELECT v.value FROM n CROSS JOIN annotation_value AS v ON v.rowid = n.i"
        " JOIN search_property AS p ON p.id = v.property WHERE p.by_default",
        (step, step, last),
    )
    for (value,) in rows:
        words.update(chunks(value))
    return [word for word, _ in words.most_common(MAX_CHUNKS)]


def main() -> None:
    started = time.perf_counter()
    with closing(sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)) as connection:
        common = common_words(connection)
        queries = [*QUERIES, common[0], *(" ".join(common[n : n + 2]) for n in range(0, 6, 2))]
        queries += [" ".join(common[:n]) for n in (3, 5, MAX_CHUNKS)]
        for text in queries:
            if time.perf_counter() - started > BUDGET:
                print("out of time")
                break
            times = []
            for _ in range(3):
                start = time.perf_counter()
                found = search(connection, SearchQuery(text, order=(LABEL,), match="any-order", count_to=MAX_COUNT))
                times.append((time.perf_counter() - start) * 1000)
            values = [hit.value for hit in found.hits[:2]]
            median = statistics.median(times)
            print(f"{text[:60]!r:63} {found.count:5} first {times[0]:5.0f} median {median:5.0f} ms {values}")


if __name__ == "__main__":
    main()
