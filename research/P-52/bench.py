"""Time P-52's search by CURIE or IRI on NCBITaxon (research/P-52/README.md).

Usage: python research/P-52/bench.py OLD_DB SCRATCH_DB

OLD_DB is a derived database of NCBITaxon with `entity` and `name_value` filled (P-48's). Its entities, prefixes and
`rdfs:label` values are copied into SCRATCH_DB (which it overwrites), in today's schema, the labels as
`annotation_value`, and the label index is built with `browl.search.fill_index`, as research/P-45/bench.py does. The
CURIEs are set as the names hook sets them, timed without the `entity_type_curie` index and then with it in place,
and the index's own build (as the names hook creates it, once the CURIEs are set) and size. Then each query is
timed as the autocomplete runs it (10 results, no count) and as the results page does (50, counted to `COUNT_TO`):
first with the built-in prefixes alone, as NCBITaxon loads (its file declares none of its own, so its CURIEs are
`obo:NCBITaxon_…`), then with `EXTRA_PREFIXES` giving `NCBITaxon`.
"""

import sqlite3
import statistics
import sys
import time
from pathlib import Path

from browl.derived import INDEXES, SCHEMA
from browl.enums import EntityType
from browl.names import curie_prefixes
from browl.precache.names import set_curies
from browl.search import SEARCH_LIMIT, SearchQuery, fill_index, fill_local_parts, search
from browl.search_page import COUNT_TO, PAGE_SIZE

LABEL = "http://www.w3.org/2000/01/rdf-schema#label"
CURIE_INDEX = INDEXES["entity.curie"][0]
P51_BUILT_INS = [
    LABEL,
    "http://www.w3.org/2000/01/rdf-schema#comment",
    "http://www.w3.org/2002/07/owl#deprecated",
    "http://www.w3.org/2002/07/owl#versionInfo",
]
EXTRA = {"NCBITaxon": "http://purl.obolibrary.org/obo/NCBITaxon_"}
ANNOTATION_PROPERTIES = frozenset({EntityType.ANNOTATION_PROPERTY})
RUNS = 20

BUILT_IN_QUERIES: list[tuple[str, frozenset[EntityType] | None]] = [
    ("obo:NCBITaxon_9606", None),
    ("OBO:NCBITaxon_9606", None),
    ("http://purl.obolibrary.org/obo/NCBITaxon_9606", None),
    ("obo:NCBITaxon_96", None),
    ("obo:", None),
    ("obo:NCBITaxon_1", ANNOTATION_PROPERTIES),
    ("rdfs:label", None),
    ("rdfs:", None),
    ("zz:9606", None),
    ("a", None),
    ("o", None),
    ("n", None),
    ("9", None),
    ("rdf", None),
    ("rdfs", None),
    ("comm", None),
    ("ncbitaxon_", None),
    ("NCBITaxon_9606", None),
    ("homo sapiens", None),
    ("x" * 40, None),
]
EXTRA_QUERIES: list[tuple[str, frozenset[EntityType] | None]] = [
    ("NCBITaxon:9606", None),
    ("ncbitaxon:9606", None),
    ("obo:NCBITaxon_9606", None),
    ("NCBITaxon:96", None),
    ("NCBITaxon:", None),
    ("NCBITaxon:1", ANNOTATION_PROPERTIES),
    ("ncbi", None),
    ("n", None),
    ("9", None),
    ("9606", None),
    ("o", None),
]


def timed_step(connection: sqlite3.Connection, label: str, sql: str | None = None, prefixes: object = None) -> float:
    """Run a build step in a transaction, print and return its time in seconds."""
    start = time.perf_counter()
    connection.execute("BEGIN")
    if sql is not None:
        connection.execute(sql)
    else:
        set_curies(prefixes, connection)  # type: ignore[arg-type]
    connection.execute("COMMIT")
    elapsed = time.perf_counter() - start
    print(f"{label}: {elapsed:.1f} s")
    return elapsed


def use_prefixes(connection: sqlite3.Connection, extra: dict[str, str]) -> list[tuple[str, str]]:
    """Store the prefixes, built-in and `extra`, in `prefix`, and return them in the names hook's order."""
    prefixes = curie_prefixes({}, extra)
    connection.execute("DELETE FROM prefix")
    connection.executemany("INSERT INTO prefix VALUES (?, ?)", sorted(prefixes))
    return prefixes


def build(old: str, scratch: Path) -> sqlite3.Connection:
    """Copy the old database's entities and labels into a scratch database in today's schema; time the CURIE steps."""
    scratch.unlink(missing_ok=True)
    connection = sqlite3.connect(scratch, isolation_level=None)
    connection.executescript(SCHEMA)
    connection.executescript("PRAGMA journal_mode = OFF; PRAGMA synchronous = OFF; PRAGMA cache_size = -262144;")
    connection.execute("ATTACH ? AS old", (f"file:{old}?mode=ro&immutable=1",))
    connection.execute(
        "INSERT INTO entity (id, iri, type, path, fragment, display_name)"
        " SELECT id, iri, type, path, fragment, display_name FROM old.entity"
    )
    # The built-ins P-51 gives entity rows on NCBITaxon, which the old database predates.
    connection.executemany(
        "INSERT INTO entity (iri, type, path) SELECT ?, 'annotation_property', ''"
        " WHERE NOT EXISTS (SELECT 1 FROM entity WHERE iri = ?1)",
        [(iri,) for iri in P51_BUILT_INS],
    )
    count = connection.execute(
        "INSERT INTO annotation_value SELECT entity, 1, value, language FROM old.name_value WHERE direct"
    ).rowcount
    connection.execute("DETACH old")
    connection.execute(
        "INSERT INTO search_property (id, iri, prose, by_default, value_count) VALUES (1, ?, 0, 1, ?)", (LABEL, count)
    )
    for sql in INDEXES["entity"] + INDEXES["annotation_value"]:
        connection.execute(sql)
    prefixes = use_prefixes(connection, {})
    timed_step(connection, "CURIEs set, without entity_type_curie", prefixes=prefixes)
    timed_step(connection, "CURIE index built afterwards (as a load does)", CURIE_INDEX)
    size = connection.execute("SELECT sum(pgsize) FROM dbstat WHERE name = 'entity_type_curie'").fetchone()[0]
    print(f"entity_type_curie: {size / 2**20:.1f} MiB")
    connection.execute("UPDATE entity SET curie = NULL")
    timed_step(connection, "CURIEs set, with entity_type_curie in place", prefixes=prefixes)
    start = time.perf_counter()
    connection.execute("BEGIN")
    fill_index(connection, ["en", "none"])
    connection.execute("COMMIT")
    print(f"labels: {count:,}, label index: {time.perf_counter() - start:.1f} s")
    local_parts(connection)
    connection.executescript("PRAGMA analysis_limit = 1000; ANALYZE;")
    return connection


def local_parts(connection: sqlite3.Connection) -> None:
    """Fill `search_local_part` afresh, as the search hook does, and print its time and size."""
    connection.execute("DELETE FROM search_local_part")
    start = time.perf_counter()
    connection.execute("BEGIN")
    fill_local_parts(connection)
    connection.execute("COMMIT")
    size = connection.execute("SELECT sum(pgsize) FROM dbstat WHERE name = 'search_local_part'").fetchone()[0]
    print(f"search_local_part: {time.perf_counter() - start:.1f} s, {size / 2**20:.1f} MiB")


def timed(reader: sqlite3.Connection, query: SearchQuery) -> tuple[list[float], list[str], int | None]:
    """Return a query's times in ms, over `RUNS` runs, its first hits' values and its count."""
    times, values, count = [], [], None
    for _ in range(RUNS):
        start = time.perf_counter()
        results = search(reader, query)
        times.append((time.perf_counter() - start) * 1000)
        values, count = [f"{hit.value} ({hit.by})" for hit in results.hits[:2]], results.count
    return times, values, count


def stats(times: list[float]) -> str:
    """Return the median, p95 and max of times in ms."""
    p95 = statistics.quantiles(times, n=20)[-1]
    return f"{statistics.median(times):.2f} / {p95:.2f} / {max(times):.2f}"


def bench(scratch: Path, queries: list[tuple[str, frozenset[EntityType] | None]]) -> None:
    """Print a table row per query: its first hits, count, and the autocomplete's and results page's times."""
    reader = sqlite3.connect(f"file:{scratch}?mode=ro&immutable=1", uri=True)
    print("| Query | First hits | Count | Autocomplete p50 / p95 / max | Results page p50 / p95 / max |")
    print("| --- | --- | --- | --- | --- |")
    for text, types in queries:
        suggest, values, _ = timed(reader, SearchQuery(text, types=types, limit=SEARCH_LIMIT))
        page, _, count = timed(reader, SearchQuery(text, types=types, limit=PAGE_SIZE, count_to=COUNT_TO))
        assert count is not None
        shown = f"more than {COUNT_TO - 1:,}" if count >= COUNT_TO else f"{count:,}"
        label = f"`{text[:48]}`" + (" (annotation properties)" if types else "")
        print(f"| {label} | {'; '.join(values)} | {shown} | {stats(suggest)} ms | {stats(page)} ms |")
    reader.close()


def main() -> None:
    old, scratch = sys.argv[1], Path(sys.argv[2])
    connection = build(old, scratch)
    connection.close()
    print("\nBuilt-in prefixes only:\n")
    bench(scratch, BUILT_IN_QUERIES)
    connection = sqlite3.connect(scratch, isolation_level=None)
    prefixes = use_prefixes(connection, EXTRA)
    connection.execute("UPDATE entity SET curie = NULL")
    timed_step(connection, "\nCURIEs set again, with EXTRA_PREFIXES NCBITaxon", prefixes=prefixes)
    local_parts(connection)
    connection.executescript("PRAGMA analysis_limit = 1000; ANALYZE;")
    connection.close()
    print("\nWith EXTRA_PREFIXES giving NCBITaxon:\n")
    bench(scratch, EXTRA_QUERIES)


if __name__ == "__main__":
    main()
