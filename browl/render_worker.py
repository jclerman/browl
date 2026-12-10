"""A render worker: a process with its own JVM that renders one panel's axioms at a time (P-35, DESIGN.md §2.1).

The web process (`browl.render`) starts each worker as `python -m browl.render_worker ROBOT_JAR JVM_OPTION...`, with a
scrubbed environment, and sends it requests on its standard input; each is a frame (`write_frame`) holding a
`Request` as JSON. The worker answers each with a frame holding a `Reply` as JSON on its standard output, once it has
sent `READY`. Anything else written to its standard output, such as the OWLAPI's logging, goes to its standard error.

It imports only what parsing and converting need (`tests/test_worker_imports.py`), and builds no `Settings`, so it
holds none of the app's secrets.
"""

import logging
import os
import signal
import sys
from collections.abc import Sequence
from typing import Annotated, BinaryIO, Literal

import jpype
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from browl import owl
from browl.axioms import TooManyAxiomsError, entity_axioms
from browl.owl import FirstErrorOnly
from browl.owlapi import FragmentError
from browl.prctl import die_with_parent
from browl.usage_axioms import usage_axioms

logger = logging.getLogger(__name__)

READY = b"ready"
"""The frame a worker sends once its JVM has started and rendered once, so its first page isn't slow."""

FRAME_HEADER_BYTES = 4
"""The length of a frame's header: its payload's length, big-endian."""

_WARM_UP_NS = "urn:browl:warm-up:"
_WARM_UP = (
    f"<{_WARM_UP_NS}E> <http://www.w3.org/1999/02/22-rdf-syntax-ns#type> <http://www.w3.org/2002/07/owl#Class> .\n"
    f"<{_WARM_UP_NS}C> <http://www.w3.org/1999/02/22-rdf-syntax-ns#type> <http://www.w3.org/2002/07/owl#Class> .\n"
    f"<{_WARM_UP_NS}E> <http://www.w3.org/2000/01/rdf-schema#subClassOf> <{_WARM_UP_NS}C> .\n"
)


class OverviewRequest(BaseModel):
    """The Overview's axioms of an entity (`browl.axioms.entity_axioms`).

    Attributes:
        ntriples: The fragment fetched for the entity (`browl.axioms.fetch_fragment`).
        iri: The entity's IRI.
    """

    model_config = ConfigDict(frozen=True)

    panel: Literal["overview"] = "overview"
    ntriples: str
    iri: str


class UsageRequest(BaseModel):
    """A Usage tab page's axioms (`browl.usage_axioms.usage_axioms`, whose arguments these are)."""

    model_config = ConfigDict(frozen=True)

    panel: Literal["usage"] = "usage"
    subject: str
    general: str
    iri: str
    subjects: dict[str, int]
    annotations: str = ""
    assertions: str = ""


type Request = Annotated[OverviewRequest | UsageRequest, Field(discriminator="panel")]


class OverviewReply(FirstErrorOnly, BaseModel):
    """An entity's axioms, for its Overview."""

    model_config = ConfigDict(frozen=True)

    kind: Literal["overview"] = "overview"
    axioms: list[owl.AnyAxiom]


class UsageReply(FirstErrorOnly, BaseModel):
    """A Usage tab page's axioms: by subject, and those of no subject."""

    model_config = ConfigDict(frozen=True)

    kind: Literal["usage"] = "usage"
    by_subject: dict[str, list[owl.AnyAxiom]]
    general: list[owl.AnyAxiom]


class FailedReply(FirstErrorOnly, BaseModel):
    """A render that failed as a render can, rather than by losing its worker.

    The OWLAPI couldn't parse an input (`browl.owlapi.FragmentError`), or the entity has too many axioms
    (`browl.axioms.TooManyAxiomsError`).

    Attributes:
        too_many: Whether there are too many axioms, rather than an input that couldn't be parsed.
        message: The error's message, which the web process logs.
    """

    model_config = ConfigDict(frozen=True)

    kind: Literal["failed"] = "failed"
    too_many: bool
    message: str


type Reply = Annotated[OverviewReply | UsageReply | FailedReply, Field(discriminator="kind")]

REQUEST: TypeAdapter[Request] = TypeAdapter(Request)
REPLY: TypeAdapter[Reply] = TypeAdapter(Reply)


def handle(request: Request) -> Reply:
    """Render a request, in a process whose JVM has started on its main thread."""
    try:
        if isinstance(request, OverviewRequest):
            return OverviewReply(axioms=entity_axioms(request.ntriples.encode(), request.iri))
        by_subject, general = usage_axioms(
            request.subject.encode(),
            request.general.encode(),
            request.iri,
            request.subjects,
            request.annotations.encode(),
            request.assertions.encode(),
        )
        return UsageReply(by_subject=by_subject, general=general)
    except FragmentError as error:
        logger.exception("Couldn't render the axioms of %s", request.iri)  # with the Java stack trace, if any
        return FailedReply(too_many=False, message=str(error))
    except TooManyAxiomsError as error:
        return FailedReply(too_many=True, message=str(error))


def frame(payload: bytes) -> bytes:
    """Return a frame: the payload's length (`FRAME_HEADER_BYTES`, big-endian), then the payload."""
    return len(payload).to_bytes(FRAME_HEADER_BYTES) + payload


def write_frame(stream: BinaryIO, payload: bytes) -> None:
    """Write a frame (`frame`)."""
    stream.write(frame(payload))
    stream.flush()


def read_frame(stream: BinaryIO) -> bytes | None:
    """Read a frame (`write_frame`); return its payload, or None at the stream's end.

    Raises:
        EOFError: The stream ended within the frame.
    """
    header = stream.read(FRAME_HEADER_BYTES)
    if not header:
        return None
    if len(header) < FRAME_HEADER_BYTES:
        raise EOFError("the stream ended within a frame's header")
    length = int.from_bytes(header)
    payload = stream.read(length)
    if len(payload) < length:
        raise EOFError("the stream ended within a frame")
    return payload


def start_java(robot_jar: str, options: Sequence[str]) -> None:
    """Start the JVM with `robot.jar` on its class path, on the main thread, as JPype needs for a clean exit.

    `-Xrs` among the options, with `interrupt=False`, leaves signals to Python.
    """
    jpype.startJVM(*options, classpath=[robot_jar], interrupt=False)


def main(argv: Sequence[str]) -> None:
    """Start the JVM, warm it up, say it's ready, and render requests until the standard input ends."""
    die_with_parent(os.getppid())
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    signal.signal(signal.SIGINT, signal.SIG_IGN)  # Ctrl-C reaches the whole process group; the web process stops it
    replies = os.fdopen(os.dup(sys.stdout.fileno()), "wb")
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    robot_jar, *options = argv
    start_java(robot_jar, options)
    handle(OverviewRequest(ntriples=_WARM_UP, iri=f"{_WARM_UP_NS}E"))
    write_frame(replies, READY)
    requests = sys.stdin.buffer
    while (frame := read_frame(requests)) is not None:
        reply = handle(REQUEST.validate_json(frame))
        write_frame(replies, REPLY.dump_json(reply))


if __name__ == "__main__":
    main(sys.argv[1:])
