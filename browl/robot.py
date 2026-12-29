"""The reasoning stage (DESIGN.md §2.4): ROBOT run as a subprocess, held to the reasoner time and heap limits (O-8).

ROBOT runs as `java -Xmx… -XX:+ExitOnOutOfMemoryError <no-network options> -jar robot.jar -vv …` in its own process
group, in the sandbox if there is one (P-30), which is stopped at the time limit, if the job's volume runs low on
space, or if the job is cancelled. A failure's reason says which limit was hit, or what else went wrong, using the
output signatures S-2 found (A-6, `failure_reason`).
"""

import asyncio
import gzip
import io
import logging
import re
import signal
import zlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from browl.compressed import plain_path
from browl.enums import Reasoner
from browl.jobs import JobContext
from browl.jobtypes import StageError
from browl.outbox import clean_up, clear_outbox, move_output, outbox_path
from browl.process import (
    FREE_SPACE_MARGIN_BYTES,
    NO_NETWORK_JAVA_OPTIONS,
    Completed,
    free_bytes,
    java,
    run_process,
)
from browl.settings import Settings
from browl.tasks import to_thread_shielded
from browl.upload import file_sha256

logger = logging.getLogger(__name__)

SHORTCUTS_QUERY = Path(__file__).parent / "sparql" / "remove-superclass-shortcuts.rq"
"""The SPARQL update that removes shortcut `rdfs:subClassOf` links after reasoning."""

AXIOM_GENERATORS = "SubClass EquivalentClass ClassAssertion"
"""The inferred axioms `robot reason` adds. Without EquivalentClass, it drops a subclass cycle's axioms as redundant and
the classes' equivalence is lost."""

ROBOT_REASONERS = {Reasoner.ELK: "ELK", Reasoner.HERMIT: "HermiT"}

REASONED = "reasoned.ttl"
"""The reasoned ontology's file name, beside the upload. ROBOT writes it to the outbox first (`browl.outbox`), under a
name ending in this one, as ROBOT picks the syntax by its suffix."""

DECOMPRESS_BYTES = 64 * 2**20
"""How much of a gzipped upload is decompressed between checks of the free space, in one thread call."""

UNSATISFIABLE_SHOWN = 10
"""How many unsatisfiable classes a failure's reason names."""

OUT_OF_MEMORY = "Terminating due to java.lang.OutOfMemoryError"
OUT_OF_MEMORY_STATUS = 3  # the JVM's exit status with -XX:+ExitOnOutOfMemoryError; ROBOT itself exits 1 on any error
KILLED_STATUS = -signal.SIGKILL
"""How a tool that the container's memory limit stopped ends: the kernel kills it without a word."""
SANDBOX_MEMORY = "the sandbox's (SANDBOX_MEM_LIMIT)"
"""Whose memory a tool killed with SIGKILL, which it wasn't sent at a limit, most likely ran out of, besides the host's
(`jvm_limit_reason`)."""
STACK_OVERFLOW = "StackOverflowError"
INCONSISTENT = "The ontology is inconsistent"
UNSATISFIABLE = re.compile(r"There are (\d+) unsatisfiable classes")
UNSATISFIABLE_CLASS = re.compile(r"unsatisfiable: (\S+)")
PARSE_ERROR = "INVALID ONTOLOGY FILE ERROR"

LOADING = "Loading the ontology"
"""The reasoning stage's progress until ROBOT names a step."""

ROBOT_STEPS = {
    "Starting reasoning": "Starting the reasoner",
    "Checking for inconsistencies": "Checking for inconsistencies",
    "Checking for unsatisfiable classes": "Checking for unsatisfiable classes",
    "Checking for unsatisfiable object properties": "Checking for unsatisfiable object properties",
    "Precomputing class hierarchy": "Precomputing the class hierarchy",
    "Finding equivalencies": "Finding equivalent classes",
    "Using these axiom generators": "Adding the inferred axioms",
    "Removing redundant subclass axioms": "Removing redundant subclass axioms",
    "Materializing imported ontologies": "Gathering the imports",
    "Materializing...": "Reasoning over the properties",
    "Materialization complete": "Adding the inferred links",
}
"""ROBOT's `-vv` log messages that start a step (S-2, research on Uberon), by their start, and the step's detail."""

SUBCOMMAND_DETAILS = {"reason": None, "materialize": "Materializing", "query": "Removing superclass shortcuts"}
"""The ROBOT subcommands browl runs (`reason_args`), and how a step's detail names each but the first."""

# ROBOT's `-vv` output: a log line, e.g.
# "2026-11-25 01:40:33,320 WARN  org.obolibrary.robot.CommandManager - <message>", then the messages in it.
_LOG_MESSAGE = re.compile(r"^\S+ \S+ +[A-Z]+ +\S+ - (.*)$")
_MATERIALIZING = re.compile(r"Materializing parents of class (\d+)/(\d+)")  # "Materializing parents of class 1/44"
_SUBCOMMAND_TOOK = re.compile(r"Subcommand Timing: (\S+) took")  # "Subcommand Timing: reason took 0.272 seconds"


@dataclass
class RobotOutput:
    """What browl keeps of ROBOT's output besides its last lines: the lines that tell failures apart.

    Attributes:
        unsatisfiable: The first `UNSATISFIABLE_SHOWN` unsatisfiable classes ROBOT listed.
        signals: The failure signatures seen (`OUT_OF_MEMORY`, `STACK_OVERFLOW`, `INCONSISTENT`, `PARSE_ERROR`).
        unsatisfiable_count: How many unsatisfiable classes ROBOT reported; None if it reported none.
    """

    unsatisfiable: list[str] = field(default_factory=list)
    signals: set[str] = field(default_factory=set)
    unsatisfiable_count: int | None = None

    def add(self, line: str) -> None:
        """Look at a line of output."""
        for signal_ in (OUT_OF_MEMORY, STACK_OVERFLOW, INCONSISTENT, PARSE_ERROR):
            if signal_ in line:
                self.signals.add(signal_)
        if match := UNSATISFIABLE.search(line):
            self.unsatisfiable_count = int(match[1])
        elif (match := UNSATISFIABLE_CLASS.search(line)) and len(self.unsatisfiable) < UNSATISFIABLE_SHOWN:
            self.unsatisfiable.append(match[1])


class RobotProgress:
    """Follow a ROBOT run's step from its `-vv` output, reporting each step's detail, and how far it got if known.

    ROBOT names its steps, but gives no percentage, except while materializing ("class 120/15000"). A subcommand
    that logs no step of its own, as `query` doesn't, is known to start when the one before it logs its time.

    Args:
        args: ROBOT's arguments, whose subcommands it follows (`SUBCOMMAND_DETAILS`).
        report: Called with each step's detail, and how far it has got, from 0 to 1, or None.
    """

    def __init__(self, args: Sequence[str], report: Callable[[str, float | None], None]) -> None:
        """Report that the ontology is loading."""
        self._subcommands = [arg for arg in args if arg in SUBCOMMAND_DETAILS]
        self._name: str | None = None  # how details name the running subcommand; None while it's the first
        self._report = report
        report(LOADING, None)

    def add(self, line: str) -> None:
        """Look at a line of output."""
        if (match := _LOG_MESSAGE.match(line)) is None:
            return
        message = match[1].strip()
        if match := _SUBCOMMAND_TOOK.match(message):
            if match[1] in self._subcommands:
                after = self._subcommands.index(match[1]) + 1
                self._name = SUBCOMMAND_DETAILS[self._subcommands[min(after, len(self._subcommands) - 1)]]
                if after < len(self._subcommands):
                    self._report(self._detail(None), None)
        elif match := _MATERIALIZING.match(message):
            done, total = int(match[1]), int(match[2])
            detail = self._detail(f"Adding the inferred links, class {done:,} of {total:,}")
            self._report(detail, done / total if total else None)
        else:
            for start, detail in ROBOT_STEPS.items():
                if message.startswith(start):
                    self._report(self._detail(detail), None)
                    return

    def _detail(self, step: str | None) -> str:
        """Return a step's detail, named for the running subcommand unless it's the first; or the subcommand's name."""
        if self._name is None:
            return step or ""
        return self._name if step is None else f"{self._name}: {step[0].lower()}{step[1:]}"


def failure_reason(completed: Completed, output: RobotOutput, settings: Settings) -> str:
    """Return why a reasoning run failed, checking for each kind of failure in S-2's order (A-6).

    Args:
        completed: How ROBOT ended.
        output: What was seen in its output.
        settings: The settings, for the limits.
    """
    limit = jvm_limit_reason(
        completed,
        "reasoning",
        timeout=f"REASONER_TIMEOUT_S ({settings.reasoner_timeout_s} s)",
        heap=f"REASONER_MAX_HEAP ({settings.reasoner_max_heap})",
        out_of_memory=OUT_OF_MEMORY in output.signals,
    )
    if limit is not None:
        return limit
    status = completed.status
    if STACK_OVERFLOW in output.signals:
        return "stack overflow: the reasoner recursed too deeply"
    if INCONSISTENT in output.signals:
        return "inconsistent ontology"
    if output.unsatisfiable_count is not None:
        shown = ", ".join(output.unsatisfiable)
        more = output.unsatisfiable_count - len(output.unsatisfiable)
        return f"{output.unsatisfiable_count} unsatisfiable classes: {shown}{f' and {more} more' if more > 0 else ''}"
    if PARSE_ERROR in output.signals:
        return f"parse error: ROBOT couldn't read the ontology:\n{completed.output}"
    return f"reasoner failed (ROBOT exit status {status}):\n{completed.output}"


def jvm_limit_reason(
    completed: Completed,
    activity: str,
    *,
    timeout: str,
    heap: str,
    out_of_memory: bool | None = None,
    container: str = SANDBOX_MEMORY,
) -> str | None:
    """Return why a JVM tool run with `-XX:+ExitOnOutOfMemoryError` stopped at a limit (A-6); None if it didn't.

    Args:
        completed: How it ended.
        activity: What it did, as a noun, e.g. "reasoning".
        timeout: Its time limit, as the reason names it, e.g. "REASONER_TIMEOUT_S (3600 s)".
        heap: Its heap limit, likewise.
        out_of_memory: Whether its output said it ran out of heap; by default, whether its last lines do.
        container: Whose memory it ran in, besides the host's, if it was killed.
    """
    if reason := completed.limit_reason(activity, timeout):
        return reason
    if out_of_memory is None:
        out_of_memory = any(OUT_OF_MEMORY in line for line in completed.tail)
    if completed.status == OUT_OF_MEMORY_STATUS and out_of_memory:
        return f"memory limit: {activity} needed more than {heap}"
    if completed.status == KILLED_STATUS:
        return f"killed: {activity} most likely ran out of memory: {container} or the host's"
    return None


def reason_args(reasoner: Reasoner, source: Path, output: Path, settings: Settings, catalog: Path) -> list[str]:
    """Return ROBOT's arguments for a reasoning run: reason, materialize if configured, then remove shortcuts."""
    name = ROBOT_REASONERS[reasoner]
    args = ["reason", "--catalog", str(catalog), "--input", str(source), "--reasoner", name]
    args += ["--axiom-generators", AXIOM_GENERATORS]
    if settings.materialize_properties:
        args += ["materialize", "--reasoner", name]
        for prop in settings.materialize_properties:
            args += ["--term", prop]
    return [*args, "query", "--update", str(SHORTCUTS_QUERY), "--output", str(output)]


async def run_robot(
    args: Sequence[str],
    directory: Path,
    settings: Settings,
    report: Callable[[str, float | None], None] | None = None,
) -> None:
    """Run ROBOT with the arguments, within the reasoner limits, in a process group stopped however this ends.

    It runs in the sandbox, if there is one (`SANDBOX_SOCKET`), and is stopped if `directory`, on the volume it writes
    to, runs low on space. If `report` is given, it's called with each step ROBOT logs (`RobotProgress`).

    Raises:
        StageError: ROBOT failed; the reason says how (`failure_reason`).
    """
    command = [
        java(),
        f"-Xmx{settings.reasoner_max_heap}",
        "-XX:+ExitOnOutOfMemoryError",
        *NO_NETWORK_JAVA_OPTIONS,
        "-jar",
        str(settings.robot_jar),
        "-vv",
        *args,
    ]
    output = RobotOutput()
    on_line = output.add
    if report is not None:
        progress = RobotProgress(args, report)

        def on_line(line: str) -> None:
            output.add(line)
            progress.add(line)

    completed = await run_process(
        command,
        on_line,
        timeout_s=settings.reasoner_timeout_s,
        watch=[directory],
        name="ROBOT",
        sandbox=settings.sandbox_socket,
    )
    if not completed.ok:
        raise StageError(failure_reason(completed, output, settings))


async def robot_to_file(
    args: Sequence[str],
    partial: Path,
    output: Path,
    settings: Settings,
    report: Callable[[str, float | None], None] | None = None,
) -> None:
    """Run ROBOT writing to `partial` in the outbox, moved to `output` once it succeeds (`browl.outbox.move_output`).

    The outbox is emptied after, so a run that fails or is stopped leaves nothing there, nor anything else a tool left
    (one job runs at a time), and nothing at `output`. The free-space watch is on `output`'s directory, on the jobs
    volume, as the outbox is.

    Raises:
        StageError: ROBOT failed, or its output isn't a regular file with one link.
    """
    try:
        await run_robot(args, output.parent, settings, report)
        # Shielded: a cancel waits for the move, so the cleanup can't run before it.
        await to_thread_shielded(move_output, partial, output)
        await to_thread_shielded(clear_outbox, settings.data_dir)
    except BaseException:
        await to_thread_shielded(clean_up, settings.data_dir, output)
        raise


async def reasoning_stage(context: JobContext) -> None:
    """Classify the ontology with the chosen reasoner, if any, setting the context's `reasoned` file and its SHA-256.

    It reasons over the upload, or the Turtle an OFN upload was converted to (`JobContext.converted`); a gzipped RDF
    upload is decompressed beside it first, and the plain file deleted after (`decompress`). ROBOT resolves
    imports only through the catalog the imports stage wrote (`browl.imports`); one missing from it fails the run, and
    with `NO_NETWORK_JAVA_OPTIONS` ROBOT can't fetch it from the web.

    Raises:
        StageError: Reasoning failed (`failure_reason`).
    """
    source = context.converted or context.upload
    if source is None or context.reasoner is Reasoner.NONE:
        return
    if context.catalog is None:
        raise StageError("internal error: the imports stage wrote no catalog")
    reasoned = source.with_name(REASONED)
    partial = await asyncio.to_thread(outbox_path, context.settings.data_dir, reasoned)
    plain = plain_path(source)
    try:
        if plain != source:
            await decompress(source, plain)
        args = reason_args(context.reasoner, plain, partial, context.settings, context.catalog)
        await robot_to_file(args, partial, reasoned, context.settings, context.report)
    finally:
        if plain != source:
            await asyncio.to_thread(plain.unlink, missing_ok=True)
    context.reasoned = reasoned
    context.report("Hashing the reasoned ontology")
    context.sha256[reasoned.name] = await asyncio.to_thread(file_sha256, reasoned)


async def decompress(source: Path, target: Path) -> None:
    """Decompress a gzipped upload to a plain file, for ROBOT, checking the free space as it's written.

    ROBOT reads a `.gz` file from a stream with no document IRI, so a relative IRI in it, such as a relative import,
    resolves to `urn:absolute:…`; an import then has no catalog entry, and the run fails. The plain file, beside the
    upload and named for it without `.gz`, resolves relative IRIs as the uncompressed upload would.

    Raises:
        StageError: The volume ran low on space, or the file couldn't be decompressed or written.
    """
    try:
        compressed = await asyncio.to_thread(gzip.open, source, "rb")
        with compressed, await asyncio.to_thread(target.open, "wb") as plain:
            while await asyncio.to_thread(_copy, compressed, plain, DECOMPRESS_BYTES):
                if await asyncio.to_thread(free_bytes, target.parent) < FREE_SPACE_MARGIN_BYTES:
                    margin = f"{FREE_SPACE_MARGIN_BYTES:,}"
                    raise StageError(f"disk space: the jobs volume fell below {margin} bytes free decompressing")
    except (OSError, EOFError, zlib.error) as error:  # gzip's errors: `BadGzipFile` (an `OSError`), cut short, corrupt
        raise StageError(f"couldn't decompress the upload for ROBOT: {error}") from error


def _copy(source: io.BufferedIOBase, target: io.BufferedIOBase, size: int) -> bool:
    """Copy up to `size` bytes; return whether there may be more."""
    copied = 0
    while copied < size and (chunk := source.read(min(1 << 20, size - copied))):
        target.write(chunk)
        copied += len(chunk)
    return copied == size
