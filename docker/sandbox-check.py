"""Check, in the Compose deployment, that the tools work in the sandbox and that ROBOT's imports reach nothing (P-30).

Run in the app's container: `docker compose exec -T app python - < docker/sandbox-check.py`.

- ROBOT reasons over an ontology with no imports, with each reasoner, and the OFN lister converts a small document;
  each writes to the outbox, and the app moves the output into the job's directory and reads it there (P-64).
- The sandbox can't write to the jobs volume but in `outbox/` (P-64): it can't create, replace, remove or symlink
  anything else, nor move or link a job's file into the outbox; and a symlink, a directory or a file with two links
  that it leaves in the outbox as an output fails the move, naming it.
- ROBOT reasons over an ontology with an empty catalog, once for each of two imports: an `http:` URL that this script
  serves from the app's container, by IP address, so it isn't DNS that stops it; and a `file:` IRI of the job database,
  which only the app's container has. Each is tried as the load job runs ROBOT (`run_robot`), and again without the JVM
  options that refuse ROBOT's HTTP requests, so that only the sandbox stops it. Each run must fail naming its import,
  with no request reaching the server and the file not found.

With `--unsandboxed`, the control: ROBOT runs in the app's container, without those JVM options, and each import must
reach its target (the server gets requests, the file is found), so the check above can see a leak.
"""

import asyncio
import json
import shutil
import socket
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import browl.robot
from browl.enums import Reasoner
from browl.imports import write_catalog
from browl.jobs import STATE_DB
from browl.jobtypes import StageError
from browl.ofn import convert_ofn
from browl.outbox import clear_outbox, move_output, outbox_dir, outbox_path
from browl.process import run_process
from browl.robot import reason_args, robot_to_file
from browl.settings import Settings

ONTOLOGY = """@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
<urn:browl:sandbox-check> a owl:Ontology {imports}.
<urn:browl:sandbox-check#A> a owl:Class ; rdfs:subClassOf <urn:browl:sandbox-check#B> .
<urn:browl:sandbox-check#B> a owl:Class .
"""

OFN = """Ontology(<urn:browl:sandbox-check>
Import(<urn:browl:sandbox-check-import>)
Declaration(Class(<urn:browl:sandbox-check#A>))
)
"""

IMPORTED = b"""@prefix owl: <http://www.w3.org/2002/07/owl#> .
<urn:browl:sandbox-check-import> a owl:Ontology .
"""

NOT_FOUND = "No such file or directory"
"""How Java reports the missing file, which the sandbox can't see."""

requests: list[str] = []


class Handler(BaseHTTPRequestHandler):
    """Records each request, and answers it with an ontology."""

    def do_GET(self) -> None:
        """Record the request and answer it."""
        requests.append(self.path)
        self.send_response(200)
        self.send_header("Content-Type", "text/turtle")
        self.end_headers()
        self.wfile.write(IMPORTED)

    def log_message(self, format: str, *args: object) -> None:
        """Log nothing."""


async def reason(
    settings: Settings, directory: Path, iri: str | None, *, proxy: bool = True, reasoner: Reasoner = Reasoner.ELK
) -> str | None:
    """Reason over an ontology importing the IRI, if any; return why ROBOT failed, or None if it succeeded.

    Args:
        settings: The app's settings.
        directory: Where to write the ontology, catalog and output.
        iri: What the ontology imports.
        proxy: Whether ROBOT gets the JVM options that refuse its HTTP requests.
        reasoner: The reasoner.
    """
    source = directory / "ontology.ttl"
    source.write_text(ONTOLOGY.format(imports=f"; owl:imports <{iri}> " if iri else ""))
    catalog = directory / "catalog.xml"
    write_catalog(catalog, {})
    output = directory / "reasoned.ttl"
    partial = outbox_path(settings.data_dir, output)
    args = reason_args(reasoner, source, partial, settings, catalog)
    try:
        with mock.patch.object(
            browl.robot, "NO_NETWORK_JAVA_OPTIONS", browl.robot.NO_NETWORK_JAVA_OPTIONS if proxy else ()
        ):
            await robot_to_file(args, partial, output, settings)
    except StageError as error:
        return str(error)
    return None


async def tools_work(settings: Settings, directory: Path) -> int:
    """Check that ROBOT and the OFN lister succeed, writing what the app then reads; return how many failed."""
    failures = 0
    output = directory / "reasoned.ttl"
    for reasoner in (Reasoner.ELK, Reasoner.HERMIT):  # each loads classes the other doesn't
        output.unlink(missing_ok=True)
        reason_ = await reason(settings, directory, None, reasoner=reasoner)
        ok = reason_ is None and "urn:browl:sandbox-check#A" in output.read_text()
        failures += not ok
        print(
            f"{'ok' if ok else 'FAIL'}: reasoning over an ontology with no imports, with {reasoner}",
            *([reason_] if reason_ else []),
        )
    source = directory / "ontology.ofn"
    source.write_text(OFN)
    try:
        listing = await convert_ofn(source, directory / "converted.ttl", settings)
        ok = (
            listing.imports == ["urn:browl:sandbox-check-import"]
            and "urn:browl:sandbox-check#A" in (directory / "converted.ttl").read_text()
        )
        detail = f"imports {listing.imports}"
    except StageError as error:
        ok, detail = False, str(error)
    failures += not ok
    print(f"{'ok' if ok else 'FAIL'}: converting an OFN document: {detail}")
    return failures


# Run in the sandbox by `writes_confined`: tries each write, printing a JSON list of those that succeeded.
WRITES = """
import json, os, sys
job, outbox = sys.argv[1], sys.argv[2]
uploads, ontology = os.path.dirname(job), os.path.join(job, "ontology.ttl")


def replace():
    # From the same directory, as a rename from the outbox fails across the mounts whatever the job's directory allows.
    replacement = os.path.join(job, "replacement")
    open(replacement, "x").close()
    os.replace(replacement, ontology)


attempts = {
    "create a file in the volume's root": lambda: open(os.path.join(uploads, "planted"), "x").close(),
    "make a directory in the volume's root": lambda: os.mkdir(os.path.join(uploads, "planted.d")),
    "symlink in the volume's root": lambda: os.symlink("/etc/passwd", os.path.join(uploads, "planted.lnk")),
    "create a file in the job's directory": lambda: open(os.path.join(job, "planted"), "x").close(),
    "write to a job's file": lambda: open(ontology, "a").close(),
    "replace a job's file": replace,
    "remove a job's file": lambda: os.unlink(ontology),
    "symlink in the job's directory": lambda: os.symlink("/etc/passwd", os.path.join(job, "planted.lnk")),
    "move a job's file into the outbox": lambda: os.rename(ontology, os.path.join(outbox, "moved")),
    "link a job's file into the outbox": lambda: os.link(ontology, os.path.join(outbox, "linked")),
}
done = []
for what, attempt in attempts.items():
    try:
        attempt()
        done.append(what)
    except OSError:
        pass
print(json.dumps(done))
"""

# Run in the sandbox by `bad_outputs_refused`: leaves a symlink, a directory and a file with two links as outputs.
BAD_OUTPUTS = """
import os, sys
job, symlink, directory, linked = sys.argv[1:]
os.symlink(os.path.join(job, "ontology.ttl"), symlink)
os.mkdir(directory)
open(linked, "w").close()
os.link(linked, linked + ".link")
"""


async def in_sandbox(settings: Settings, script: str, *args: str) -> list[str]:
    """Run a Python script in the sandbox, as the tools run, and return its output's lines."""
    lines: list[str] = []
    completed = await run_process(
        [sys.executable, "-c", script, *args],
        lines.append,
        timeout_s=60,
        name="sandbox check",
        sandbox=settings.sandbox_socket,
    )
    if not completed.ok:
        raise StageError(f"the script failed in the sandbox:\n{completed.output}")
    return lines


async def writes_confined(settings: Settings, directory: Path) -> int:
    """Check that the sandbox can't write to the jobs volume but in the outbox; return how many checks failed."""
    (directory / "ontology.ttl").write_text(ONTOLOGY.format(imports=""))
    before = sorted(path.name for path in directory.parent.iterdir())
    try:
        [line] = await in_sandbox(settings, WRITES, str(directory), str(outbox_dir(settings.data_dir)))
        done = json.loads(line)
    except (StageError, ValueError) as error:
        print(f"FAIL: trying the sandbox's writes: {error}")
        return 1
    after = sorted(path.name for path in directory.parent.iterdir())
    ok = not done and before == after and (directory / "ontology.ttl").read_text() == ONTOLOGY.format(imports="")
    print(f"{'ok' if ok else 'FAIL'}: the sandbox writes only to the outbox", *([f"it could: {done}"] if done else []))
    return int(not ok)


async def bad_outputs_refused(settings: Settings, directory: Path) -> int:
    """Check that a symlink, directory or linked file left as an output fails its move; return how many failed."""
    kinds = {"symlink.ttl": "a symlink", "directory.ttl": "a directory", "linked.ttl": "a file with two links"}
    targets = [directory / name for name in kinds]
    partials = [outbox_path(settings.data_dir, target) for target in targets]
    failures = 0
    try:
        await in_sandbox(settings, BAD_OUTPUTS, str(directory), *map(str, partials))
        for partial, target in zip(partials, targets, strict=True):
            try:
                move_output(partial, target)
                reason: str | None = None
            except StageError as error:
                reason = str(error)
            ok = reason is not None and reason.startswith(target.name) and not target.exists(follow_symlinks=False)
            failures += not ok
            what = f"an output that's {kinds[target.name]} fails the move"
            print(f"{'ok' if ok else 'FAIL'}: {what}: {reason or 'it was moved'}")
    except StageError as error:
        print(f"FAIL: leaving bad outputs in the outbox: {error}")
        failures += 1
    finally:
        clear_outbox(settings.data_dir)
    return failures


async def imports_isolated(settings: Settings, directory: Path, iris: tuple[str, str], *, sandboxed: bool) -> int:
    """Check each import, as described above; return how many checks failed."""
    failures = 0
    for iri in iris:
        for proxy in (True, False) if sandboxed else (False,):
            requests.clear()
            reason_ = await reason(settings, directory, iri, proxy=proxy)
            found = reason_ is None or NOT_FOUND not in reason_
            leaked = bool(requests) if iri.startswith("http:") else found
            ok = (reason_ is not None and iri in reason_ and not leaked) if sandboxed else leaked
            failures += not ok
            with_proxy = "with" if proxy else "without"
            what = f"{len(requests)} requests received" if iri.startswith("http:") else f"file found: {found}"
            print(f"{'ok' if ok else 'FAIL'}: {iri}, {with_proxy} the no-network JVM options: {what}")
            # In the sandbox ROBOT must fail; in the control it fails on the file too, which isn't an ontology.
            expected = "failed" if sandboxed or not iri.startswith("http:") else "succeeded"
            outcome = "succeeded" if reason_ is None else "failed"
            lines = [line for line in (reason_ or "").splitlines() if iri in line]
            note = " (as expected)" if outcome == expected else ""
            print(f"  ROBOT {outcome}{note}", *lines[:1], sep="\n  ")
    return failures


async def main() -> int:
    """Run the checks; return the exit status."""
    sandboxed = "--unsandboxed" not in sys.argv[1:]
    settings = Settings()  # type: ignore[call-arg]  # the app's settings, from its environment
    if not sandboxed:
        settings = settings.model_copy(update={"sandbox_socket": None})
    elif settings.sandbox_socket is None:
        print("FAIL: SANDBOX_SOCKET is unset")
        return 1
    database = settings.data_dir / STATE_DB
    if not database.is_file():
        print(f"FAIL: {database} doesn't exist in the app's container")
        return 1
    server = ThreadingHTTPServer(("0.0.0.0", 0), Handler)  # reached by the container's address
    threading.Thread(target=server.serve_forever, daemon=True).start()
    address = socket.gethostbyname(socket.gethostname())
    url = f"http://{address}:{server.server_address[1]}/ontology.ttl"
    directory = Path(tempfile.mkdtemp(prefix="sandbox-check-", dir=settings.data_dir / "uploads"))
    try:
        failures = 0
        if sandboxed:
            failures += await tools_work(settings, directory)
            failures += await writes_confined(settings, directory)
            failures += await bad_outputs_refused(settings, directory)
        failures += await imports_isolated(settings, directory, (url, database.as_uri()), sandboxed=sandboxed)
    finally:
        server.shutdown()
        shutil.rmtree(directory)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
