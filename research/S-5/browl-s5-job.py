"""Print browl's load job state and its usage table's, as JSON: run in the app container (browl-s5-load.sh).

Usage: docker exec -i <app container> python - < research/S-5/browl-s5-job.py
"""

import json
import sqlite3
from pathlib import Path

DATA = Path("/data")
row = (
    sqlite3.connect(DATA / "state.sqlite3")
    .execute("SELECT generation, stage, started_at, finished_at, failed_stage, reason, triples, stage_seconds FROM job")
    .fetchone()
)
if row is None:
    print(json.dumps({"generation": None}))
else:
    gen, stage, started, finished, failed, reason, triples, seconds = row
    table = DATA / "usages" / f"{gen}.sqlite3"
    print(
        json.dumps(
            {
                "generation": gen,
                "stage": stage,
                "started_at": started,
                "finished_at": finished,
                "failed_stage": failed,
                "reason": reason,
                "triples": triples,
                "stage_seconds": json.loads(seconds),
                "usage_table_mtime": table.stat().st_mtime if table.exists() else None,
            }
        )
    )
