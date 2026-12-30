"""Time and count the links in prose from a stack's derived database, without its app (research/P-89/README.md).

Usage:
    python research/P-89/offline.py all NAME [OUT]     # every entity with prose: time, characters, links, choices
    python research/P-89/offline.py limits NAME        # `link_prose` on 100,000 shown characters of the worst texts
    python research/P-89/offline.py text NAME LABEL N  # one of them, N characters shown: limits runs each in a process
"""

import json
import random
import subprocess
import sys
import time
import tracemalloc

from common import SEED, database, percentile, prose, summary

import browl.prose
from browl.mentions import MentionIndex
from browl.pages import cut_text, kept_chars
from browl.prose import link_prose
from browl.settings import Settings

SETTINGS = Settings.model_validate({"BASE_URL": "http://localhost:8000/", "AUTH_DISABLED": True})
STRING = "http://www.w3.org/2001/XMLSchema#string"
DEFINITION = "http://purl.obolibrary.org/obo/IAO_0000115"
OBO = "http://purl.obolibrary.org/obo/"
SHOWN = 1_000  # MAX_LITERAL_CHARS
VALUE = 2 * SHOWN  # what's looked up of a longer value: MAX_LITERAL_CHARS and MAX_KEY_CHARS


def literals(values):
    from browl.annotations import LiteralValue

    return [
        (property_, LiteralValue(lexical=value, datatype=STRING, language=language))
        for property_, value, language in values
    ]


def everything(name: str, out: str | None) -> None:
    connection = database(name)
    index = MentionIndex.read(connection, SETTINGS)
    rows = []
    for iri, values in prose(connection).items():
        given = literals(values)
        start = time.perf_counter()
        linked = link_prose(connection, index, given, SETTINGS, iri, "_browl", "")
        ms = (time.perf_counter() - start) * 1000
        per_value = []
        for key in given:
            segments = linked.segments.get(key, ())
            marked = [s for s in segments if s.link or s.choice]
            shown = len(cut_text(key[1].lexical, SHOWN))
            per_value.append((len(marked), sum(len(s.text) for s in marked), shown))
        segments = [s for each in linked.segments.values() for s in each]
        rows.append(
            {
                "iri": iri,
                "ms": ms,
                "chars": sum(kept_chars(value, SHOWN) for _, value, _ in values),
                "links": sum(s.link is not None for s in segments),
                "choices": sum(s.choice is not None for s in segments),
                "lists": len(linked.choice_lists),
                "offered": sum(len(each.choices) for each in linked.choice_lists),
                "linked": sum(marked for _, marked, _ in per_value),
                "values": per_value,
            }
        )
    if out:
        with open(out, "w") as file:
            file.writelines(json.dumps(row) + "\n" for row in rows)
    print(f"{name}: {len(rows):,} entities with prose; median / p95 / max")
    print(f"  link_prose, ms: {summary([row['ms'] for row in rows], 2)}")
    slowest = sorted(rows, key=lambda row: -row["ms"])[:3]
    print("  slowest:", [(row["iri"], round(row["ms"], 1), row["chars"]) for row in slowest])
    chars = [row["chars"] for row in rows]
    print(f"  shown prose characters: {summary(chars, 0)}; p99 {percentile(chars, 99):,.0f}")
    print("  most:", [(row["iri"], row["chars"]) for row in sorted(rows, key=lambda row: -row["chars"])[:5]])
    print(f"  pages above 5,000: {sum(n > 5000 for n in chars)}; above 10,000: {sum(n > 10000 for n in chars)}")
    for part in ("links", "choices", "lists", "offered"):
        print(f"  {part} a page: {summary([row[part] for row in rows], 0)}")
    both = [row["links"] + row["choices"] for row in rows]
    print(f"  links and choices a page: {summary(both, 0)}; pages with none: {both.count(0) / len(both):.1%}")
    share = [100 * row["linked"] / row["chars"] for row in rows if row["chars"]]
    of_all = 100 * sum(row["linked"] for row in rows) / sum(chars)
    print(f"  share of a page's prose linked, %: {summary(share)}; of all: {of_all:.1f}")
    values = [value for row in rows for value in row["values"] if value[2]]
    print(f"  links and choices a value: {summary([n for n, _, _ in values], 0)} ({len(values):,} values)")
    print(f"  share of a value linked, %: {summary([100 * marked / shown for _, marked, shown in values])}")


def hostile_texts(connection) -> dict[str, list[str]]:
    """Return the worst texts of research/P-88/bench.py's hostile, as words to join with a space."""
    names = connection.execute(
        "SELECT DISTINCT value FROM annotation_value WHERE property IN (SELECT id FROM search_property"
        " WHERE by_default) AND length(value) < 200 ORDER BY value"
    ).fetchall()
    names = [f"{value};" for (value,) in names]
    entities = connection.execute("SELECT iri, curie FROM entity WHERE curie IS NOT NULL ORDER BY iri").fetchall()
    shuffled = random.Random(SEED)
    shuffled.shuffle(names)
    shuffled.shuffle(entities)
    return {
        "different names": names,
        "different names, the shortest first": sorted(names, key=len),
        "different IRIs": [iri for iri, _ in entities],
        "IRIs that differ from an entity's in case": [iri.upper() for iri, _ in entities],
        "different CURIEs, `:` as `_`": [curie.replace(":", "_") for _, curie in entities],
        "the ends of different IRIs": [iri.replace(OBO, "") for iri, _ in entities],
        "one-letter tokens": ["a"] * 200_000,
        "punctuation": ["." * 1000] * 400,
        "a letter and 1 M combining marks": ["a" + "\u0301" * 10**6],
        "the start of entities' IRIs": [OBO * 10_000],
    }


def as_values(words: list[str], shown: int) -> list[str]:
    """Return values that show this many characters, each as long as is looked up of one."""
    text, count = " ".join(words), shown // SHOWN
    text = (text * (count * VALUE // len(text) + 1))[: count * VALUE]
    return [text[start : start + VALUE] for start in range(0, len(text), VALUE)]


def one_text(name: str, label: str, shown: int) -> None:
    browl.prose.MAX_PROSE_CHARS = shown
    connection = database(name)
    index = MentionIndex.read(connection, SETTINGS)
    given = literals([(DEFINITION, value, None) for value in as_values(hostile_texts(connection)[label], shown)])
    times = []
    for _ in range(3):
        start = time.perf_counter()
        linked = link_prose(connection, index, given, SETTINGS, None, "_browl", "")
        times.append((time.perf_counter() - start) * 1000)
    tracemalloc.start()  # after the timed runs, which it would slow
    link_prose(connection, index, given, SETTINGS, None, "_browl", "")
    more = tracemalloc.get_traced_memory()[1] / 2**20
    segments = [s for each in linked.segments.values() for s in each]
    marked = sum(1 for s in segments if s.link or s.choice)
    print(f"{label} | {shown:,} | {min(times):.0f} | {more:.1f} | {marked:,} | {len(linked.choice_lists):,}")


def limits(name: str) -> None:
    print("text | shown characters | ms, fastest of 3 | peak MB of Python's | links and choices | lists")
    runs = [(label, 100_000) for label in hostile_texts(database(name))]
    runs += [("different names", shown) for shown in (10_000, 20_000, 50_000)]
    for label, shown in runs:
        subprocess.run([sys.executable, __file__, "text", name, label, str(shown)], check=True)


if __name__ == "__main__":
    match sys.argv[1:]:
        case ["all", name, *out]:
            everything(name, out[0] if out else None)
        case ["limits", name]:
            limits(name)
        case ["text", name, label, shown]:
            one_text(name, label, int(shown))
        case _:
            sys.exit(__doc__)
