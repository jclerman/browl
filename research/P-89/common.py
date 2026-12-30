"""What P-89's scripts share: a stack's derived database, its entities' pages, and percentiles."""

import http.client
import os
import sqlite3
import statistics
import urllib.parse
from collections import defaultdict
from pathlib import Path

DATA = Path(__file__).resolve().parent / "data"
STACKS = Path(os.environ.get("P89_DIR", "."))  # as for stack.sh
SEED = 402


def database(name: str) -> sqlite3.Connection:
    (path,) = (STACKS / name / "data" / "derived").glob("*.sqlite3")
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def pages(connection: sqlite3.Connection) -> list[tuple[str, str]]:
    """Return each entity page's IRI and URL; a hash IRI's is what the hash page's script fetches."""
    rows = connection.execute("SELECT DISTINCT iri, path, fragment FROM entity WHERE type != 'ontology' ORDER BY iri")
    return [
        (
            iri,
            path
            if fragment is None
            else "/_browl/hash?" + urllib.parse.urlencode({"path": path, "fragment": fragment}),
        )
        for iri, path, fragment in rows
    ]


def prose(connection: sqlite3.Connection) -> dict[str, list[tuple[str, str, str | None]]]:
    """Return each entity's prose, by IRI, as (property, value, language), those of a punned IRI together, once each."""
    values: defaultdict[str, dict[tuple[str, str, str | None], None]] = defaultdict(dict)
    for iri, *value in connection.execute(
        "SELECT e.iri, p.iri, v.value, v.language FROM annotation_value AS v JOIN entity AS e ON e.id = v.entity"
        " JOIN search_property AS p ON p.id = v.property WHERE p.prose ORDER BY v.rowid"
    ):
        values[iri][tuple(value)] = None
    return {iri: list(each) for iri, each in values.items()}


def most_prose(connection: sqlite3.Connection, count: int) -> list[str]:
    """Return the IRIs of the entities with the most prose, as shown: each value cut at 1,000 characters."""
    shown = {iri: sum(min(len(value), 1000) for _, value, _ in values) for iri, values in prose(connection).items()}
    return sorted(shown, key=lambda iri: -shown[iri])[:count]


def get(connection: http.client.HTTPConnection, url: str, links: bool = True) -> tuple[bytes, http.client.HTTPResponse]:
    headers = {} if links else {"x-p89-links": "off"}
    try:
        connection.request("GET", url, headers=headers)
        response = connection.getresponse()
    except (http.client.RemoteDisconnected, ConnectionResetError, BrokenPipeError):  # closed as idle: sent again
        connection.close()
        connection.request("GET", url, headers=headers)
        response = connection.getresponse()
    return response.read(), response


def percentile(numbers: list[float], percent: int) -> float:
    if percent == 100 or len(numbers) == 1:
        return max(numbers)
    return statistics.quantiles(numbers, n=100, method="inclusive")[percent - 1]


def summary(numbers: list[float], digits: int = 1) -> str:
    return " / ".join(f"{percentile(numbers, percent):,.{digits}f}" for percent in (50, 95, 100))
