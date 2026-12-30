"""Time the API's route for mentions, without HTTP, on P-88's databases (research/P-90/README.md).

Usage: python research/P-90/bench.py {times|beside} NAME   # hpo, uberon, radlex or ncbitaxon, built by P-88's build.py
"""

import asyncio
import json
import random
import sqlite3
import statistics
import sys
import time
from pathlib import Path

import browl.api_mentions
from browl.api_mentions import find
from browl.api_models import MentionsRequest
from browl.links import read_entity_links
from browl.mentions import MentionIndex
from browl.settings import Settings

DATA = Path(__file__).resolve().parents[1] / "P-88" / "data"
SETTINGS = Settings.model_validate({"BASE_URL": "http://localhost/", "AUTH_DISABLED": True})
SEED = 403


def database(name: str) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{DATA / name / 'derived' / '1.sqlite3'}?mode=ro", uri=True, check_same_thread=False)


def texts(connection: sqlite3.Connection) -> dict[str, str]:
    """Return long texts: the ontology's own prose, and others made to have many matches."""
    chosen = random.Random(SEED)
    limit = " LIMIT 400000"  # enough for a million characters, on NCBITaxon too
    prose = connection.execute(
        "SELECT DISTINCT value FROM annotation_value WHERE property IN (SELECT id FROM search_property WHERE prose)"
        f" ORDER BY value{limit}"
    ).fetchall()
    names = connection.execute(
        "SELECT DISTINCT value FROM annotation_value WHERE length(value) < 200"
        f" AND property IN (SELECT id FROM search_property WHERE by_default) ORDER BY rowid{limit}"
    ).fetchall()
    iris = connection.execute(f"SELECT DISTINCT iri FROM entity ORDER BY id{limit}").fetchall()
    for rows in (prose, names, iris):
        chosen.shuffle(rows)
    return {
        "its own prose": " ".join(value for (value,) in prose),
        "different names": " ".join(f"{value};" for (value,) in names),
        "different names, the shortest first": " ".join(f"{v};" for v in sorted((v for (v,) in names), key=len)),
        "different IRIs": " ".join(iri for (iri,) in iris),
        "the same short name": f"{min((v for (v,) in names if len(v) > 2 and v.isalpha()), key=len)} " * 250_000,
        "punctuation": "." * 1_000_000,
        # U+0F73 decomposes to two marks, so it's the slowest to normalize.
        "combining marks, all on one letter": "x" + "\u0f73" * 999_999,
        "combining marks, 30 to a letter": f"x{'\u0f73' * 30} " * 31_250,
    }


def times(name: str) -> None:
    connection = database(name)
    index = MentionIndex.read(connection, SETTINGS)
    browl.api_mentions.MAX_RESPONSE_BYTES = 10**9  # so that the sizes are the whole responses'
    print("text | characters | ms, empty cache | ms, cached | of it, the lookup | MB | mentions | matches")
    for label, text in texts(connection).items():
        for chars in (10_000, 100_000, 1_000_000):
            if len(text) < chars:
                continue
            query = MentionsRequest(text=text[:chars])
            taken = []
            for _ in range(3):
                index.terms.cache_clear()
                start = time.perf_counter()
                find(connection, index, query, "_browl", "")
                taken.append(time.perf_counter() - start)
            start = time.perf_counter()
            body = find(connection, index, query, "_browl", "")
            cached = time.perf_counter() - start
            lookup = browl.api_mentions.MentionLookup(connection, index, index.linked)
            start = time.perf_counter()
            lookup.find(query.text)
            alone = time.perf_counter() - start
            found = json.loads(body)
            print(
                f"{label} | {chars:,} | {min(taken) * 1000:,.0f} | {cached * 1000:,.0f} | {alone * 1000:,.0f}"
                f" | {len(body) / 1e6:.2f} | {len(found['mentions']):,} | {len(found['matches']):,}"
            )


async def beside(name: str) -> None:
    """Print how long a small read in the thread pool takes, and the event loop's longest stall, beside long texts."""
    connection = database(name)
    index = MentionIndex.read(connection, SETTINGS)
    query = MentionsRequest(text=texts(connection)["different names"][:100_000])
    iris = [iri for (iri,) in connection.execute("SELECT iri FROM entity LIMIT 50")]

    async def repeat(done: asyncio.Event) -> None:
        own = database(name)
        while not done.is_set():
            index.terms.cache_clear()
            await asyncio.to_thread(find, own, index, query, "_browl", "")

    print("long texts at once | small read, ms: median / p95 / max | loop's stall, ms: p95 / max")
    for threads in (0, 1, 2, 4):
        done = asyncio.Event()
        tasks = [asyncio.create_task(repeat(done)) for _ in range(threads)]
        reads, stalls = [], []
        end = time.perf_counter() + 8
        while time.perf_counter() < end:
            start = time.perf_counter()
            await asyncio.to_thread(read_entity_links, connection, iris, "_browl", "")
            reads.append((time.perf_counter() - start) * 1000)
            start = time.perf_counter()
            await asyncio.sleep(0.002)
            stalls.append((time.perf_counter() - start) * 1000 - 2)
        done.set()
        await asyncio.gather(*tasks)
        read, stall = (statistics.quantiles(each, n=100) for each in (reads, stalls))
        print(
            f"{threads} | {read[49]:.1f} / {read[94]:.1f} / {max(reads):.1f} | {stall[94]:.1f} / {max(stalls):.1f}",
        )


if __name__ == "__main__":
    match sys.argv[1:]:
        case ["times", name]:
            times(name)
        case ["beside", name]:
            asyncio.run(beside(name))
        case _:
            sys.exit(__doc__)
