"""Sample the loaded ontology's class IRIs from the app's derived database, as S-5b's sample_radlex.py did from a file.

The 5 hubs are the classes with the most usages (`usage_ref` rows), then 5,000 other classes at random, fixed seed.
Runs in the app container, which has the database:
    docker exec -i browl-p24b-app-1 python - < research/P-24b/sample_iris.py > research/P-24b/data/iris.txt
"""

import random
import sqlite3
from pathlib import Path

db = max(Path("/data/derived").glob("*.sqlite3"), key=lambda p: p.stat().st_mtime)
con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
hubs = [
    iri
    for (iri,) in con.execute(
        "SELECT e.iri FROM entity e JOIN usage_ref u ON u.entity = e.id"
        " WHERE e.type = 'class' AND NOT e.undeclared GROUP BY e.id ORDER BY count(*) DESC LIMIT 5"
    )
]
classes = sorted(
    iri for (iri,) in con.execute("SELECT iri FROM entity WHERE type = 'class' AND NOT undeclared") if iri not in hubs
)
print("\n".join(hubs + sorted(random.Random(5).sample(classes, 5000))))
