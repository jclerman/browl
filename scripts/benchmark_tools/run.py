"""Measure how browl loads and serves an ontology, on a stack of its own, as docs/BENCHMARKS.md describes.

Usage: `poetry run python -m scripts.benchmark_tools.run FILE [--runs N] [--cpus N] [--out DIR]`

It builds the images from the checkout, then for each run starts the Compose project `browl-benchmark` with empty
volumes, uploads FILE with no reasoner, waits until it's served and its Usage table built, and runs `benchmark_queries`
twice: for first views, then for views again. It saves each run's results in DIR as JSON and prints them (`report`).

Other stacks aren't touched, but stop them first, and leave the computer otherwise idle: they'd compete for its CPUs and
memory. The project's own containers and volumes are removed before and after each run. The site has no sign-in, so
it's published to this computer only. It takes about 1½ minutes a run for RadLex or Uberon, and a quarter of an hour for
NCBITaxon, plus the build.
"""

import argparse
import json
import os
import re
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from scripts.benchmark_tools import benchmark_queries, report

ROOT = Path(__file__).parents[2]
HERE = Path(__file__).parent
PROJECT = "browl-benchmark"
SAMPLER = f"{PROJECT}-sampler"
ADDRESS = "127.0.0.1:8087"
BASE = f"http://{ADDRESS}"
SETTLE_S = 5  # between the end of the load's work and reading the memory
UNITS = {"KiB": 1 / 1024, "MiB": 1.0, "GiB": 1024.0}
# Run in the app's container: the job's record, and when its Usage table was finished, if it is.
READ_JOB = """
import json, pathlib, sqlite3
db = sqlite3.connect("file:/data/state.sqlite3?mode=ro", uri=True, timeout=5)
db.row_factory = sqlite3.Row
job = dict(db.execute("SELECT * FROM job").fetchone() or {})
table = pathlib.Path(f"/data/usages/{job.get('generation')}.sqlite3")
print(json.dumps({**job, "usage_table_at": table.stat().st_mtime if table.exists() else None}))
"""


def output(*command: str | Path) -> str:
    """Run a command and return its output."""
    return subprocess.run(command, check=True, stdout=subprocess.PIPE, text=True).stdout


def container(service: str) -> str:
    """Return the name of a service's container."""
    return f"{PROJECT}-{service}-1"


class Stack:
    """The benchmark's Compose project: the packaged compose file and its defaults, built from the checkout."""

    def __init__(self, settings: Path, cpus: float) -> None:
        """Write the app's settings to the file `settings`; `start` limits each container to `cpus` cores."""
        self.cpus = cpus
        settings.write_text(f"BASE_URL={BASE}/\nAUTH_DISABLED=true\n")
        # In place of the checkout's .env, for the app and for the compose files' variables.
        self.command: list[str | Path] = [
            "docker",
            "compose",
            "--project-directory",
            ROOT,
            "--env-file",
            settings,
            "-p",
            PROJECT,
        ]
        for file in (ROOT / "browl/deploy/docker-compose.yml", ROOT / "docker/build.yml"):
            self.command += ["-f", file]
        self.environment = {
            **os.environ,
            "BROWL_ENV_FILE": str(settings),
            "BROWL_PORT": ADDRESS,
            "BROWL_VERSION": output(ROOT / "scripts/version.sh").strip(),
        }

    def compose(self, *arguments: str) -> None:
        """Run a Compose command on the project."""
        subprocess.run([*self.command, *arguments], check=True, env=self.environment)

    def start(self) -> None:
        """Start the project, and limit its containers' CPU use.

        The limit is set on the containers, as only the packaged compose file may configure the sandbox
        (tests/test_compose.py).
        """
        self.compose("up", "--detach", "--wait")
        output("docker", "update", "--cpus", str(self.cpus), *map(container, report.CONTAINERS))

    def remove(self) -> None:
        """Remove the project's containers and volumes, and the sampler."""
        subprocess.run(["docker", "rm", "--force", SAMPLER], check=False, capture_output=True)
        self.compose("down", "--volumes")


def start_sampler() -> None:
    """Start sampling the containers' CPU counters (`sample_cpu`); its log has the samples."""
    ids = [
        f"{name}={output('docker', 'inspect', '-f', '{{.Id}}', container(name)).strip()}" for name in report.CONTAINERS
    ]
    output("docker", "run", "--detach", "--name", SAMPLER, "--cgroupns", "host", "--network", "none",
           "-v", "/sys/fs/cgroup:/sys/fs/cgroup:ro", "-v", f"{HERE / 'sample_cpu.py'}:/sample_cpu.py:ro",
           f"{PROJECT}-app", "python", "-B", "/sample_cpu.py", *ids)  # fmt: skip


def memory() -> dict[str, float]:
    """Return the memory each container uses, in MiB, as `docker stats` has it."""
    found = {}
    for name in report.CONTAINERS:
        usage = output("docker", "stats", "--no-stream", "--format", "{{.MemUsage}}", container(name))
        match = re.match(r"([\d.]+)([KMG]iB) /", usage)
        if not match:
            raise RuntimeError(f"docker stats: unexpected memory {usage!r}")
        found[name] = float(match[1]) * UNITS[match[2]]
    return found


def disk() -> dict[str, int]:
    """Return the MiB the triple store, derived data and Usage table take."""
    paths = {"/fuseki/databases": "triple store", "/data/derived": "derived data", "/data/usages": "Usage table"}
    lines = output("docker", "exec", container("app"), "du", "-sm", *paths).splitlines()
    return {paths[path]: int(size) for size, path in (line.split("\t") for line in lines)}


def load(file: Path) -> dict[str, Any]:
    """Upload the ontology, wait until it's served and its Usage table built, and return the job's record."""
    form = ["-F", "reasoner=none", "-F", "stop_serving=false", "-F", f"ontology=@{file}"]
    upload = f"{BASE}/_browl/admin/upload"
    status = output("curl", "-sS", "-o", os.devnull, "-w", "%{http_code}", *form, upload)
    if status != "303":
        raise RuntimeError(f"the upload was refused: HTTP {status}")
    while True:
        job: dict[str, Any] = json.loads(output("docker", "exec", container("app"), "python", "-c", READ_JOB))
        if job["failed_stage"]:
            raise RuntimeError(f"the load failed in {job['failed_stage']}: {job['reason']}")
        if job["finished_at"] and job["usage_table_at"]:
            return job
        time.sleep(1)


def measure(stack: Stack, file: Path) -> report.Result:
    """Return the results of one run, on new containers and empty volumes."""
    stack.remove()
    try:
        stack.start()
        start_sampler()
        job = load(file)
        time.sleep(SETTLE_S)
        used = {"idle after the load": memory()}
        queries = {view: benchmark_queries.measure(BASE) for view in ("first views", "viewed again")}
        used["after the queries"] = memory()
        samples = [json.loads(line) for line in output("docker", "logs", SAMPLER).splitlines()]
        return {
            "file": file.name,
            "browl": stack.environment["BROWL_VERSION"],
            "cpus": stack.cpus,
            "triples": job["triples"],
            "started_at": datetime.fromisoformat(job["started_at"]).timestamp(),
            "finished_at": datetime.fromisoformat(job["finished_at"]).timestamp(),
            "usage_table_at": job["usage_table_at"],
            "stage_seconds": json.loads(job["stage_seconds"]),
            "memory_mib": used,
            "disk_mib": disk(),
            "queries": queries,
            "cpu_samples": samples,
        }
    finally:
        stack.remove()


def main() -> None:
    """Build the images, do the runs, and save and print their results."""
    parser = argparse.ArgumentParser(description="Measure how browl loads and serves an ontology.")
    parser.add_argument("file", type=Path, help="the ontology: .ttl, .rdf, .owl or .ofn, or one of these gzipped")
    parser.add_argument("--runs", type=int, default=1, help="how many runs, one after another (default 1)")
    parser.add_argument("--cpus", type=float, default=2, help="the most CPU cores for each container (default 2)")
    parser.add_argument("--out", type=Path, default=ROOT / ".cache/benchmarks", help="where to save the results")
    arguments = parser.parse_args()
    file = arguments.file.resolve(strict=True)
    arguments.out.mkdir(parents=True, exist_ok=True)
    label = f"{file.name.split('.')[0]}-{datetime.now():%Y%m%d-%H%M%S}"
    paths = []
    with tempfile.TemporaryDirectory() as directory:
        stack = Stack(Path(directory) / "env", arguments.cpus)
        stack.compose("build")
        for number in range(1, arguments.runs + 1):
            path = arguments.out / f"{label}-{number}.json"
            path.write_text(json.dumps(measure(stack, file)) + "\n")
            paths.append(path)
    report.main(paths)
    print("\nSaved:", *paths, sep="\n")


if __name__ == "__main__":
    main()
