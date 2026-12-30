"""Build a derived database with what finds mentions, from an ontology file, and measure it (research/P-88/README.md).

Usage:
    python research/P-88/build.py NAME ONTOLOGY_FILE

It needs no Fuseki: Jena's `riot` (`make jena`) turns the file into N-Triples, whose entities and string values are
stored by the pre-caching hooks' own functions. The database is research/P-88/data/NAME/derived/1.sqlite3, and what
was measured is printed as JSON.
"""

import json
import os
import resource
import subprocess
import sys
import time
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path

from browl import derived
from browl.enums import EntityType, Reasoner
from browl.names import curie_prefixes, name_property_iris
from browl.precache import names, values
from browl.precache.deprecated import is_true, mark_deprecated
from browl.precache.entities import ENTITY_TYPES, Reserved, insert_entities
from browl.precache.mentions import MAX_NAME_TOKENS, default_properties, fill_mentions, id_property_iris, placeholders
from browl.prefixes import read_prefixes
from browl.rdf import OWL, RDF, RDFS, Literal, parse_tsv_term
from browl.settings import Settings
from browl.tokenizer import words
from browl.urls import URLMapper

ROOT = Path(__file__).resolve().parent.parent.parent
DATA = Path(__file__).resolve().parent / "data"
RIOT = ROOT / ".cache/jena/bin/riot"
TYPE, SUB_PROPERTY, DEPRECATED = f"<{RDF}type>", f"<{RDFS}subPropertyOf>", f"<{OWL}deprecated>"
BATCH = 50_000


def peak_mb() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 2**20  # bytes on macOS


def rss_mb() -> float:
    return int(subprocess.check_output(["ps", "-o", "rss=", "-p", str(os.getpid())])) / 1024


def size_mb(connection, *tables: str) -> float:
    marks = ", ".join("?" * len(tables))
    return connection.execute(f"SELECT sum(pgsize) FROM dbstat WHERE name IN ({marks})", tables).fetchone()[0] / 2**20


def stage(path: Path, connection) -> tuple[dict[tuple[str, EntityType], None], dict[str, Counter[int]], set[str]]:
    """Stage the file's string values and sub-properties; return its entities, word counts and deprecated IRIs."""
    entities: dict[tuple[str, EntityType], None] = {}
    kinds: dict[str, EntityType] = {}
    counts: defaultdict[str, Counter[int]] = defaultdict(Counter)
    rows, subs = [], []
    deprecated: set[str] = set()
    with subprocess.Popen(
        [RIOT, "--output=ntriples", path], stdout=subprocess.PIPE, text=True, encoding="utf-8"
    ) as riot:
        assert riot.stdout is not None
        for line in riot.stdout:
            if not line.startswith("<"):
                continue
            subject, predicate, rest = line.split(" ", 2)
            if predicate == TYPE:
                kind = ENTITY_TYPES.get(rest[1:-4])
                if kind is not None:
                    entities[subject[1:-1], kind] = None
                    kinds[subject[1:-1]] = kind
            elif predicate == SUB_PROPERTY and rest.startswith("<"):
                subs.append((subject[1:-1], rest[1:-4]))
            elif rest.startswith('"'):
                literal = parse_tsv_term(rest[:-3])
                assert isinstance(literal, Literal)
                if predicate == DEPRECATED and is_true(literal):
                    deprecated.add(subject[1:-1])
                if literal.language is None and literal.datatype != values.XSD_STRING:
                    continue
                counts[predicate[1:-1]][len(literal.value.split())] += 1
                rows.append((subject[1:-1], predicate[1:-1], literal.value, literal.language))
                if len(rows) == BATCH:
                    connection.executemany("INSERT INTO value_staging VALUES (?, ?, ?, ?)", rows)
                    rows.clear()
    if riot.returncode:
        sys.exit("riot failed")
    connection.executemany("INSERT INTO value_staging VALUES (?, ?, ?, ?)", rows)
    pairs = set(subs)
    while more := {(a, d) for a, b in pairs for c, d in subs if b == c} - pairs:
        pairs |= more
    connection.executemany("INSERT INTO sub_staging VALUES (?, ?)", sorted(pairs))
    for prop in list(counts):
        if kinds.get(prop, EntityType.ANNOTATION_PROPERTY) != EntityType.ANNOTATION_PROPERTY:
            del counts[prop]
            connection.execute("DELETE FROM value_staging WHERE property = ?", (prop,))
        else:
            entities[prop, EntityType.ANNOTATION_PROPERTY] = None
    return entities, counts, deprecated


def kinds(connection, counts: dict[str, Counter[int]]) -> dict[str, list]:
    """Return each property's values' words, and its kind."""
    rows = connection.execute("SELECT iri, prose, by_default, value_count FROM search_property ORDER BY iri")
    return {
        iri: [values.median(counts[iri]), values.percentile(counts[iri], 90), max(counts[iri]), *row]
        for iri, *row in rows
        if iri in counts
    }


def too_long(rows) -> int:
    return sum(len(words(text)) > MAX_NAME_TOKENS for (text,) in rows)


def main() -> None:
    name, path = sys.argv[1], Path(sys.argv[2])
    settings = Settings.model_validate({"BASE_URL": "http://localhost:8000/", "AUTH_DISABLED": True})
    prefixes = curie_prefixes(read_prefixes(path), {})
    meta = derived.Meta(1, Reasoner.NONE, datetime.now(UTC))
    report: dict[str, object] = {"name": name}
    with derived.build(DATA / name, meta, {"research": "P-88"}) as connection:
        start = time.perf_counter()
        values.create_staging(connection)
        entities, counts, deprecated = stage(path, connection)
        insert_entities(entities, URLMapper(settings.base_url, settings.reserved_prefix), Reserved(), connection)
        report["entities"] = len(entities)
        del entities
        derived.create_indexes(connection, "entity")
        report["deprecated"] = mark_deprecated(deprecated, connection)
        names.store_prefixes(prefixes, connection)
        names.set_curies(prefixes, connection)
        derived.create_indexes(connection, "entity.curie")
        values.fill_staged(name_property_iris(settings), counts, prefixes, connection)
        report["everything before, s"] = round(time.perf_counter() - start, 1)
        print(json.dumps(report), file=sys.stderr)
        report["properties: median, 90th percentile, longest, prose, searched by default, values"] = kinds(
            connection, counts
        )
        before, peak = rss_mb(), peak_mb()
        start = time.perf_counter()
        fill_mentions(id_property_iris(settings), connection)
        report["fill_mentions, s"] = round(time.perf_counter() - start, 1)
        report["resident before, MB"] = round(before)
        report["peak before and after, MB"] = [round(peak), round(peak_mb())]
    connection = derived.connect(DATA / name, 1, {"research": "P-88"})
    report["names"] = connection.execute("SELECT count(*), count(DISTINCT name) FROM mention_name").fetchone()
    report["IDs"] = connection.execute("SELECT count(*), count(DISTINCT name) FROM mention_id").fetchone()
    report["trie, MB"] = round(connection.execute("SELECT length(trie) FROM mention_trie").fetchone()[0] / 2**20, 2)
    report["mention_name, MB"] = round(size_mb(connection, "mention_name"), 1)
    report["mention_id, MB"] = round(size_mb(connection, "mention_id"), 1)
    report["file, MB"] = round((DATA / name / "derived/1.sqlite3").stat().st_size / 2**20)
    default = default_properties(connection)
    names_ = connection.execute(
        f"SELECT value FROM annotation_value WHERE length(value) > 50 AND property IN ({placeholders(default)})",
        tuple(default),
    )
    report["names left out as too long"] = too_long(names_)
    report["IRIs left out as too long"] = too_long(connection.execute("SELECT iri FROM entity WHERE length(iri) > 50"))
    connection.close()
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
