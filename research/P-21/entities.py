"""List the loaded ontology's entity pages, with each entity's usage count, as TSV: run in the app container.

Every entity of the derived database's `entity` table but the ontology itself (classes, properties, individuals, the
deprecated ones included, as each has a page), with its usage count from the usage table (0 when it has none). Columns:
`id type usages overview`, the last the URL, relative to the site's root, of the entity's Overview; its Usage tab's
first page adds `tab=usage` to the query (workload.py). A hash entity's pages are its hash route's
(`hash?path=…&fragment=…`), as the hash-IRI script fetches them; the browser's request for the hash page's shell,
which is the same for every entity sharing the path, is left out.

Usage: docker exec -i browl-p21-app-1 python - < research/P-21/entities.py > research/P-21/data/<onto>-entities.tsv
"""

import sqlite3
import sys
import urllib.parse
from pathlib import Path

DATA = Path("/data")
PREFIX = "_browl"  # RESERVED_PREFIX's default

generation = sqlite3.connect(DATA / "state.sqlite3").execute("SELECT generation FROM job").fetchone()[0]
derived = sqlite3.connect(DATA / "derived" / f"{generation}.sqlite3")
usages = sqlite3.connect(DATA / "usages" / f"{generation}.sqlite3")
counts = dict(usages.execute("SELECT entity, count FROM usage_count"))


rows = derived.execute("SELECT id, type, path, fragment FROM entity WHERE type != 'ontology' ORDER BY id")
out = sys.stdout
out.write("id\ttype\tusages\toverview\n")
for id_, type_, path, fragment in rows:
    if fragment is None:
        overview = path
    else:
        overview = f"/{PREFIX}/hash?" + urllib.parse.urlencode({"path": path, "fragment": fragment})
    out.write(f"{id_}\t{type_}\t{counts.get(id_, 0)}\t{overview}\n")
