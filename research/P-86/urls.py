"""Print a list of page requests for traffic.py, one `kind<TAB>URL` per line: run in the app container, once loaded.

A mix of what visitors ask for, in a seeded random order, no URL twice, so that no page comes from browl's page cache:

- `overview` (50%): entities' pages, half of them drawn from the 20,000 most used by Zipf's law (alpha 0.8, as P-21's
  workload), whose pages are the largest, half uniformly from all.
- `usage` (10%): the first page of the Usage tab, of entities drawn likewise.
- `tree` (15%): opening a class in the class tree (the htmx fragment of its children), half of the 20,000 classes with
  the most descendants, by Zipf's law, half uniformly from the classes with children.
- `suggest` (20%): autocomplete, for the first 3-8 characters of a random entity's name.
- `search` (5%): a page of Advanced search results, for the first word of a random entity's name.

Usage: docker exec -i browl-p86-app-1 python - < research/P-86/urls.py > research/P-86/data/requests.tsv
"""

import random
import sqlite3
import sys
from pathlib import Path
from urllib.parse import quote, urlencode

COUNT = 20_000
MIX = {"overview": 0.5, "usage": 0.1, "tree": 0.15, "suggest": 0.2, "search": 0.05}
TOP = 20_000
ALPHA = 0.8
DATA = Path("/data")
rng = random.Random(86)
generation = sqlite3.connect(DATA / "state.sqlite3").execute("SELECT generation FROM served").fetchone()[0]
db = sqlite3.connect(f"file:{DATA}/derived/{generation}.sqlite3?mode=ro", uri=True)
db.execute(f"ATTACH 'file:{DATA}/usages/{generation}.sqlite3?mode=ro' AS usages")
last = db.execute("SELECT max(id) FROM entity").fetchone()[0]


def zipf(ranked: list, count: int) -> list:
    """Draw `count` without replacement, rank r's weight 1 / r**ALPHA (Efraimidis and Spirakis's method)."""
    keyed = [(rng.random() ** ((rank + 1) ** ALPHA), item) for rank, item in enumerate(ranked)]
    return [item for _, item in sorted(keyed, reverse=True)[:count]]


def random_rows(sql: str, count: int) -> list:
    """Return `count` different rows of random entity ids; `sql` gives an id's row, or none."""
    rows: dict = {}
    while len(rows) < count:
        row = db.execute(sql, (rng.randrange(1, last + 1),)).fetchone()
        if row and row[0]:
            rows[row[0]] = row
    return list(rows.values())


def entity_paths(count: int) -> list[str]:
    """Return `count` or a few fewer entity pages' paths, half popular and half random."""
    popular = zipf(
        [
            path
            for (path,) in db.execute(
                "SELECT e.path FROM usages.usage_count u JOIN entity e ON e.id = u.entity"
                " WHERE e.type != 'ontology' AND e.fragment IS NULL ORDER BY u.count DESC, e.id LIMIT ?",
                (TOP,),
            )
        ],
        count // 2,
    )
    anyone = random_rows(
        "SELECT path FROM entity WHERE id = ? AND type != 'ontology' AND fragment IS NULL", count - count // 2
    )
    return list(dict.fromkeys([*popular, *(path for (path,) in anyone)]))


def names(count: int) -> list[str]:
    rows = random_rows("SELECT display_name FROM entity WHERE id = ? AND type = 'class'", count)
    return [name for (name,) in rows]


wanted = {kind: round(share * COUNT) for kind, share in MIX.items()}
nodes = zipf(
    [
        iri
        for (iri,) in db.execute(
            "SELECT e.iri FROM counts c JOIN entity e ON e.id = c.node WHERE c.hierarchy = 'class'"
            " ORDER BY c.descendants DESC, e.id LIMIT ?",
            (TOP,),
        )
    ],
    wanted["tree"] // 2,
)
nodes += [
    iri
    for (iri,) in random_rows(
        "SELECT e.iri FROM entity e JOIN counts c ON c.node = e.id AND c.hierarchy = 'class'"
        " WHERE e.id = ? AND c.children > 0",
        wanted["tree"] // 2,
    )
]
urls = {
    "overview": entity_paths(wanted["overview"]),
    "usage": [path + "?tab=usage" for path in entity_paths(wanted["usage"])],
    "tree": [f"/_browl/tree/classes?node={quote(iri, safe='')}&at=t-0-0" for iri in dict.fromkeys(nodes)],
    "suggest": [
        "/_browl/search?" + urlencode({"suggest": 1, "q": name[: rng.randint(3, 8)], "sub_property_values": "true"})
        for name in names(wanted["suggest"])
    ],
    "search": [
        "/_browl/search?" + urlencode({"q": name.split()[0], "sub_property_values": "true"})
        for name in names(wanted["search"])
    ],
}
lines = [f"{kind}\t{url}" for kind, each in urls.items() for url in dict.fromkeys(each)]
rng.shuffle(lines)
sys.stdout.write("\n".join(lines) + "\n")
