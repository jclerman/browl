"""Follow a load job's progress: run in the app container while a load runs (load.sh). Prints a JSON line each time
the job's stage or progress detail changes (the job table's `stage` and `detail`, which browl records at most every
2 s, PROGRESS_S), with the time, until the job is finished or the usage table exists. summary.py turns the lines into
each step's time: a pre-caching hook's ("Hook 3 of 13, names · …"), the loader's phases, registering the store.

Usage: docker exec -i -e LABEL=<label> -e START=<generation before the upload> <app container> \
           python - < research/jena-6.4.0/jobwatch.py
"""

import json
import os
import sqlite3
import time
from pathlib import Path

DATA = Path("/data")
LABEL = os.environ.get("LABEL", "")


def now() -> float:
    return round(time.time(), 2)


def read() -> tuple | None:
    """The job's row, from a new connection each time, as the app may replace the file."""
    db = sqlite3.connect(DATA / "state.sqlite3")
    try:
        return db.execute("SELECT generation, stage, detail, finished_at FROM job").fetchone()
    except sqlite3.OperationalError:  # no table yet
        return None
    finally:
        db.close()


START = os.environ.get("START", "")  # the generation before the upload (load.sh), as the job may start before this
start = int(START) if START else None
last = None
deadline = time.time() + 3 * 3600
while time.time() < deadline:
    row = read()
    if row and row[0] != start:
        gen, stage, detail, finished = row
        if (stage, detail) != last:
            last = (stage, detail)
            print(
                json.dumps({"label": LABEL, "t": round(time.time(), 2), "gen": gen, "stage": stage, "detail": detail}),
                flush=True,
            )
        if finished and (DATA / "usages" / f"{gen}.sqlite3").exists():
            print(
                json.dumps(
                    {"label": LABEL, "t": round(time.time(), 2), "gen": gen, "stage": "usage-table", "detail": None}
                )
            )
            break
    time.sleep(0.25)
