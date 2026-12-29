"""Measure and sample the mentions found in an ontology's own prose (research/P-88/README.md).

Usage:
    python research/P-88/bench.py time NAME            # matching all its prose; loading the trie; the slowest values
    python research/P-88/bench.py memory NAME          # loading the trie into a new process
    python research/P-88/bench.py common NAME [N]      # the N texts most often matched by name
    python research/P-88/bench.py sample NAME [N]      # N random mentions by name, with their context, to read
    python research/P-88/bench.py guards NAME [N]      # what each guard stops, with its N commonest texts
    python research/P-88/bench.py properties NAME      # mentions by the names' properties, the entities' types, case
    python research/P-88/bench.py plurals NAME [N]     # words missed whose singular is a name, with N examples
    python research/P-88/bench.py hostile NAME         # huge and repetitive texts

NAME is a database that build.py built. An entity's own names don't count in its prose, as on its page (P-89).
"""

import os
import random
import re
import resource
import statistics
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

import browl.mentions
from browl import derived
from browl.enums import MentionMatchedBy
from browl.mentions import Mention, MentionIndex, find_mentions
from browl.tokenizer import tokenize

DATA = Path(__file__).resolve().parent / "data"
SEED = 88
KEYS = {"research": "P-88"}


def prose(connection) -> list[tuple[int, str, str, str | None]]:
    return connection.execute(
        "SELECT v.entity, e.iri, v.value, v.language FROM annotation_value AS v JOIN entity AS e ON e.id = v.entity"
        " WHERE v.property IN (SELECT id FROM search_property WHERE prose) ORDER BY v.rowid"
    ).fetchall()


def found(connection, index: MentionIndex) -> Iterator[tuple[str, str, Mention]]:
    """Yield each mention in the prose, with the prose and its entity's IRI, less those of the entity itself."""
    for _, iri, text, language in prose(connection):
        for mention in find_mentions(connection, text, language=language, index=index):
            if all(entity.iri != iri for entity in mention.entities):
                yield iri, text, mention


def timed(connection, index: MentionIndex) -> None:
    texts = prose(connection)
    start = time.perf_counter()
    for _ in range(20):
        MentionIndex.read(connection)
    print(f"reading the index, trie included: {(time.perf_counter() - start) / 20 * 1000:.1f} ms")
    times, by, tokens, characters, ambiguous = [], Counter(), 0, 0, 0
    pages: Counter[int] = Counter()
    for entity, _, text, language in texts:
        start = time.perf_counter()
        mentions = find_mentions(connection, text, language=language, index=index)
        times.append(time.perf_counter() - start)
        pages[entity] += times[-1]
        by.update(mention.by for mention in mentions)
        ambiguous += sum(len({entity.iri for entity in mention.entities}) > 1 for mention in mentions)
        tokens += len(tokenize(text))
        characters += len(text)
    print(f"{len(texts):,} prose values, {characters:,} characters, {tokens:,} tokens")
    print(f"all: {sum(times):.2f} s, {sum(times) / tokens * 1e6:.2f} µs a token")
    for label, numbers in (("a value", times), ("an entity's values", list(pages.values()))):
        cuts = statistics.quantiles(numbers, n=100)
        print(f"{label}: median {cuts[49] * 1000:.3f}, p95 {cuts[94] * 1000:.3f}, max {max(numbers) * 1000:.2f} ms")
    print(f"mentions: {dict(by)}; of several IRIs: {ambiguous:,}")


def footprint_mb() -> float:
    """Return the process's memory without shared or freed pages, as macOS's `footprint` gives it."""
    report = subprocess.check_output(["/usr/bin/footprint", "-f", "bytes", str(os.getpid())], text=True)
    return int(re.search(r"Footprint: (\d+) B", report)[1]) / 2**20


def memory(path: Path) -> None:
    """Measure what loading the trie adds to a new process, then and at its peak, and how long it takes."""
    connection = derived.connect(path, 1, KEYS)
    before = footprint_mb()
    start = time.perf_counter()
    index = MentionIndex.read(connection)
    took = time.perf_counter() - start
    connection.close()
    print(
        f"{len(index.trie):,} names and identifiers; loaded in {took * 1000:.1f} ms; memory {before:.0f} MB before,"
        f" {footprint_mb():.0f} MB after; peak resident {peak_mb():.0f} MB"
    )


def peak_mb() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 2**20  # bytes on macOS


def common(connection, index: MentionIndex, count: int) -> None:
    texts = Counter(
        text[m.start : m.end].lower() for _, text, m in found(connection, index) if m.by == MentionMatchedBy.NAME
    )
    print(f"{texts.total():,} mentions by name, of {len(texts):,} texts")
    for text, times in texts.most_common(count):
        print(f"{times:6} {text}")


def sample(connection, index: MentionIndex, count: int) -> None:
    every = [item for item in found(connection, index) if item[2].by == MentionMatchedBy.NAME]
    for number, (iri, text, mention) in enumerate(random.Random(SEED).sample(every, count), start=1):
        before = text[max(0, mention.start - 60) : mention.start]
        after = text[mention.end : mention.end + 40]
        context = " ".join(f"{before}[[{text[mention.start : mention.end]}]]{after}".split())
        names = {f"{name.property.rpartition('#')[2].rpartition('/')[2]}={name.value}" for name in mention.names}
        entities = [f"{e.iri.rpartition('/')[2]}" for e in mention.entities]
        print(f"{number}. ({iri.rpartition('/')[2]}) {context}\n     -> {entities[:4]} {sorted(names)[:4]}")


def guards(connection, index: MentionIndex, count: int) -> None:
    """For each guard, count the mentions found only without it."""
    texts = prose(connection)

    def all_mentions() -> dict[tuple[int, int, int], str]:
        return {
            (n, m.start, m.end): text[m.start : m.end].lower()
            for n, (_, iri, text, language) in enumerate(texts)
            for m in find_mentions(connection, text, language=language, index=index)
            if all(entity.iri != iri for entity in m.entities)
        }

    base = all_mentions()
    everything = {"MIN_NAME_CHARS": 0, "FUNCTION_WORDS": frozenset(), "_SIGNS": frozenset(), "_same_language": always}
    for name, off in everything.items():
        kept = getattr(browl.mentions, name)
        setattr(browl.mentions, name, off)
        more = Counter(text for key, text in all_mentions().items() if key not in base)
        setattr(browl.mentions, name, kept)
        print(f"{name}: {more.total():,}: " + ", ".join(f"{t} ({n})" for t, n in more.most_common(count)))


def always(*languages: str | None) -> bool:
    return True


def by_property(connection, index: MentionIndex) -> None:
    """Count the mentions by name by the property of the names, the type of the entities, and case."""
    properties, only, kinds, capitals = Counter(), Counter(), Counter(), Counter()
    total = 0
    for _, text, mention in found(connection, index):
        if mention.by != MentionMatchedBy.NAME:
            continue
        total += 1
        named = {name.property.rpartition("/")[2] for name in mention.names}
        properties.update(named)
        if len(named) == 1:
            only.update(named)
        kinds.update({entity.type.value for entity in mention.entities})
        written = text[mention.start : mention.end]
        if not written.isupper() and all(name.value.isupper() for name in mention.names):
            capitals[f"{written} -> {mention.names[0].value}"] += 1
    print(f"{total:,} mentions by name; by property (and by no other):")
    print(", ".join(f"{name} {n} ({only[name]})" for name, n in properties.most_common()))
    print(f"by type: {dict(kinds)}")
    print(f"names all in capitals, though the text isn't: {capitals.total()}: {capitals.most_common(25)}")


def plurals(connection, index: MentionIndex, count: int) -> None:
    """Count the tokens in no mention that end in "s", and with it removed end a name that matches."""
    missed: Counter[str] = Counter()
    total = 0
    for _, _, text, language in prose(connection):
        mentions = find_mentions(connection, text, language=language, index=index)
        total += len(mentions)
        for token in tokenize(text):
            if len(token.text) < 4 or not token.text.endswith("s") or token.text.endswith("ss"):
                continue
            singular = f"{text[: token.end - 1]} "
            start = max(0, token.start - 200)
            for mention in find_mentions(connection, singular[start:], language=language, index=index):
                if start + mention.end == token.end - 1 and not any(
                    m.start <= start + mention.start and m.end >= token.end for m in mentions
                ):
                    missed[text[start + mention.start : token.end].lower()] += 1
    print(f"{missed.total():,} plurals missed, beside {total:,} mentions found; the commonest:")
    print(", ".join(f"{text} ({times})" for text, times in missed.most_common(count)))


def hostile(connection, index: MentionIndex) -> None:
    name = connection.execute(
        "SELECT v.value FROM mention_name AS n JOIN annotation_value AS v ON v.rowid = n.value"
        " GROUP BY n.name ORDER BY count(*) DESC LIMIT 1"
    ).fetchone()[0]
    texts = {
        "one token of 1 M letters": "a" * 10**6,
        "1 M letters in one-letter tokens": "a " * (5 * 10**5),
        "1 M punctuation characters": "." * 10**6,
        "1 M underscores and letters": "a_" * (5 * 10**5),
        "an IRI of 1 M characters, all punctuation at its end": "http://x/" + ")" * 10**6,
        "1 M characters of `://`": "://" * 333_333,
        "1 M characters of short IRIs": "a://b " * 166_666,
        f"1 M characters of the name on most values, {name!r}": f"{name}, " * (10**6 // (len(name) + 2)),
        "1 M accented characters": "é" * 10**6,
    }
    names = connection.execute(
        "SELECT DISTINCT value FROM annotation_value WHERE property IN (SELECT id FROM"
        " search_property WHERE by_default) LIMIT 40000"
    ).fetchall()
    texts["1 M characters of different names"] = "; ".join(value for (value,) in names)[: 10**6]
    for label, text in texts.items():
        start = time.perf_counter()
        mentions = find_mentions(connection, text, index=index)
        print(f"{label}: {time.perf_counter() - start:.2f} s, {len(mentions):,} mentions")
    print(f"peak memory: {peak_mb():.0f} MB")


def main() -> None:
    if sys.argv[1] == "memory":
        return memory(DATA / sys.argv[2])
    connection = derived.connect(DATA / sys.argv[2], 1, KEYS)
    index = MentionIndex.read(connection)
    count = [int(sys.argv[3])] if len(sys.argv) > 3 else []
    match sys.argv[1]:
        case "time":
            timed(connection, index)
        case "common":
            common(connection, index, *(count or [60]))
        case "sample":
            sample(connection, index, *(count or [100]))
        case "guards":
            guards(connection, index, *(count or [15]))
        case "properties":
            by_property(connection, index)
        case "plurals":
            plurals(connection, index, *(count or [30]))
        case "hostile":
            hostile(connection, index)


if __name__ == "__main__":
    main()
