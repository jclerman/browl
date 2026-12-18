"""Tests for the OWL Functional Syntax lister and converter (`browl.ofn`): exact imports, no loads, limits."""

import asyncio
import os
from pathlib import Path

import pytest

import browl.ofn
import browl.outbox
from browl.jobtypes import StageError
from browl.ofn import convert_ofn
from browl.outbox import UPLOADS_DIR, outbox_dir
from browl.process import Completed
from browl.settings import Settings
from tests.conftest import find_robot_jar
from tests.helpers import CancelInMove, StaticServer, cancel_from_thread, make_settings, turtle

pytestmark = pytest.mark.anyio

EX = "http://example.org/"


def left(data_dir: Path) -> list[str]:
    """Return the files a conversion left in `data_dir`, but the uploads directory, whose outbox must be empty."""
    assert not list(outbox_dir(data_dir).iterdir())
    return sorted(path.name for path in data_dir.iterdir() if path.name != UPLOADS_DIR)


def write_outputs(command: list[str]) -> None:
    """Write the outputs a conversion's command names, the Turtle and the listing, as the converter would."""
    for path in command[-2:]:
        Path(path).write_text('{"imports": [], "names": [], "declared": []}')


@pytest.fixture
def settings(data_dir: Path) -> Settings:
    """Return test settings with the tests' robot.jar."""
    return make_settings({"ROBOT_JAR": str(find_robot_jar()), "REASONER_MAX_HEAP": "512m"})


async def test_lists_what_the_owlapi_reads(java: None, site: StaticServer, settings: Settings, tmp_path: Path) -> None:
    """Check that the imports a regex scan missed (PR #70's review, M1) are listed, and nothing is fetched or read.

    Each import is one the OWLAPI reads in a way a scan didn't: a prefix redefined in a comment, a non-ASCII prefix
    name, a comment inside `Import(`, the predeclared `rdfs:` prefix, an IRI kept as written (`a/../b`), and an
    `Import` after an annotation. The local file imports a page of the server, which would be requested if it were
    read.
    """
    url, requested = site.url, site.requested
    secret = tmp_path / "secret.ttl"
    secret.write_text(turtle(f"{EX}secret", f"{url}/from-secret"))
    source = tmp_path / "o.ofn"
    source.write_text(
        f"Prefix(a:=<{url}/>)\n# Prefix(a:=<{EX}decoy/>)\nPrefix(é:=<{url}/uni/>)\n"
        f"Ontology(<{EX}o>\nImport(a:prefixdup)\nImport(é:unicode)\nImport(# c\n<{url}/comment>)\n"
        f"Import(rdfs:builtin)\nImport(<{url}/a/../dotdot>)\nImport(<{secret.as_uri()}>)\n"
        f'Annotation(rdfs:comment "x")\nImport(<{url}/late>)\nDeclaration(Class(<{EX}A>))\n'
        f'Declaration(AnnotationProperty(<{EX}note>))\nAnnotationAssertion(<{EX}undeclared> <{EX}A> "x")\n)\n',
        encoding="utf-8",
    )
    output = tmp_path / "o.ttl"
    found = await convert_ofn(source, output, settings)
    assert sorted(found.imports) == sorted(
        [
            f"{url}/prefixdup",
            f"{url}/uni/unicode",
            f"{url}/comment",
            "http://www.w3.org/2000/01/rdf-schema#builtin",
            f"{url}/a/../dotdot",
            secret.as_uri(),
            f"{url}/late",
        ]
    )
    assert requested == []
    assert found.declared == {f"{EX}note"}  # as written: the Turtle declares the undeclared one too
    text = output.read_text()
    assert f"<{EX}A>" in text or ":A" in text
    assert f"{url}/a/../dotdot" in text
    assert left(tmp_path) == ["o.ofn", "o.ttl", "secret.ttl"]


async def test_relative_import_left_out(java: None, settings: Settings, tmp_path: Path) -> None:
    """Check that a relative import is listed but left out of the Turtle, whose base would resolve it differently."""
    source = tmp_path / "o.ofn"
    source.write_text(f"Ontology(<{EX}o> <{EX}o/1>\nImport(<rel.owl>)\nImport(<{EX}b>)\n)\n")
    output = tmp_path / "o.ttl"
    listing = await convert_ofn(source, output, settings)
    assert sorted(listing.imports) == [f"{EX}b", "rel.owl"]
    assert listing.names == {f"{EX}o", f"{EX}o/1"}
    text = output.read_text()
    assert "rel.owl" not in text
    assert f"{EX}b" in text


async def test_parse_error(java: None, settings: Settings, tmp_path: Path) -> None:
    """Check that a file the OWLAPI can't read as OFN fails with a parse error, leaving no output."""
    source = tmp_path / "o.ofn"
    source.write_text(f"Ontology(<{EX}o>\nSubClassOf(\n")
    output = tmp_path / "o.ttl"
    with pytest.raises(StageError, match=r"^parse error: the OWLAPI couldn't read it as OWL Functional Syntax:\n"):
        await convert_ofn(source, output, settings)
    assert left(tmp_path) == ["o.ofn"]


async def test_time_limit(java: None, tmp_path: Path, data_dir: Path) -> None:
    """Check that the conversion is held to the reasoner time limit: its source is a pipe nothing is written to."""
    settings = make_settings({"ROBOT_JAR": str(find_robot_jar()), "REASONER_TIMEOUT_S": "1"})
    source = tmp_path / "o.ofn"
    os.mkfifo(source)
    with pytest.raises(
        StageError, match=r"^time limit: the OFN conversion took longer than REASONER_TIMEOUT_S \(1 s\)$"
    ):
        await convert_ofn(source, tmp_path / "o.ttl", settings)
    assert left(tmp_path) == ["o.ofn"]


@pytest.mark.parametrize(
    ("completed", "expected"),
    [
        (Completed(3, tail=("java.lang.OutOfMemoryError: Java heap space",)), r"^memory limit: the OFN conversion "),
        (Completed(-9), r"^killed: the OFN conversion most likely ran out of memory: "),
    ],
)
async def test_memory_reasons(
    completed: Completed, expected: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, data_dir: Path
) -> None:
    """Check that a conversion past its heap limit, or killed, as by the sandbox's memory limit, says so."""

    async def run_process(*args: object, **kwargs: object) -> Completed:
        return completed

    monkeypatch.setattr(browl.ofn, "run_process", run_process)
    with pytest.raises(StageError, match=expected):
        await convert_ofn(tmp_path / "o.ofn", tmp_path / "o.ttl", make_settings())


BAD_OUTPUTS = {
    "symlink": "is a symlink, not a regular file",
    "directory": "isn't a regular file",
    "linked": "has 2 links, not one",
}
"""What a compromised sandbox could leave as an output, and why it fails."""


@pytest.mark.parametrize("kind", BAD_OUTPUTS)
@pytest.mark.parametrize("bad", ["o.ttl", "o.imports.json"])
async def test_bad_output_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, data_dir: Path, bad: str, kind: str
) -> None:
    """Check that an output that isn't a regular file with one link, as a compromised sandbox could leave, fails.

    Nothing is read or kept. The listing is the outputs' second, read only once moved and checked; a symlink to a file
    of the app's isn't read.
    """
    secret = tmp_path / "secret.json"
    secret.write_text('{"imports": [], "names": [], "declared": []}')

    async def run_process(command: list[str], **kwargs: object) -> Completed:
        turtle_, listed = Path(command[-2]), Path(command[-1])
        assert turtle_.parent == listed.parent == outbox_dir(data_dir)
        for path, name in ((turtle_, "o.ttl"), (listed, "o.imports.json")):
            if name != bad:
                path.write_text(secret.read_text())
            elif kind == "symlink":
                path.symlink_to(secret)
            elif kind == "directory":
                path.mkdir()
            else:
                path.write_text(secret.read_text())
                path.with_name(f"{path.name}.link").hardlink_to(path)
        return Completed(0)

    monkeypatch.setattr(browl.ofn, "run_process", run_process)
    with pytest.raises(StageError, match=f"^{bad} {BAD_OUTPUTS[kind]}$"):
        await convert_ofn(tmp_path / "o.ofn", tmp_path / "o.ttl", make_settings())
    assert left(tmp_path) == ["secret.json"]


# The outputs moved in before the cancel: none while it runs, the Turtle, or the Turtle and then the listing.
CANCELLED_AT = {"running": [], "moved": ["o.ttl"], "listed": ["o.ttl", "o.imports.json"]}


@pytest.mark.parametrize("when", CANCELLED_AT)
async def test_cancelled_conversion_leaves_no_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, data_dir: Path, when: str
) -> None:
    """Check that a conversion cancelled while it runs, or once its Turtle or listing is moved in, leaves no output.

    The Turtle is moved before the listing is read, so cancelled then, it's removed from beside the upload.
    """
    running = asyncio.Event()

    async def run_process(command: list[str], **kwargs: object) -> Completed:
        write_outputs(command)
        if when == "running":
            running.set()
            await asyncio.Event().wait()
        return Completed(0)

    moved: list[str] = []
    move_output = browl.ofn.move_output
    loop = asyncio.get_running_loop()

    def recording_move(source: Path, target: Path) -> None:
        move_output(source, target)
        moved.append(target.name)
        if moved == CANCELLED_AT[when]:
            cancel_from_thread(loop, task)

    monkeypatch.setattr(browl.ofn, "run_process", run_process)
    monkeypatch.setattr(browl.ofn, "move_output", recording_move)
    task = asyncio.create_task(convert_ofn(tmp_path / "o.ofn", tmp_path / "o.ttl", make_settings()))
    if when == "running":
        await running.wait()
        task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert moved == CANCELLED_AT[when]
    assert left(tmp_path) == []


@pytest.mark.parametrize("target", ["o.ttl", "o.imports.json"])
async def test_cancel_during_move_waits_for_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, data_dir: Path, target: str
) -> None:
    """Check that a conversion cancelled while its Turtle or listing is being moved removes it once it's in (#314)."""

    async def run_process(command: list[str], **kwargs: object) -> Completed:
        write_outputs(command)
        return Completed(0)

    cancel = CancelInMove(tmp_path / target)
    cancel.patch(monkeypatch, browl.ofn)
    monkeypatch.setattr(browl.ofn, "run_process", run_process)
    cancel.task = asyncio.create_task(convert_ofn(tmp_path / "o.ofn", tmp_path / "o.ttl", make_settings()))
    with pytest.raises(asyncio.CancelledError):
        await cancel.task
    assert left(tmp_path) == []


@pytest.mark.parametrize("status", [0, 1])
async def test_cancel_during_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, data_dir: Path, status: int
) -> None:
    """Check that a conversion, failed or not, cancelled each time it removes its listing leaves no output (#314).

    A failed run leaves its outputs in the outbox; a run that succeeded, the Turtle beside the upload.
    """

    async def run_process(command: list[str], **kwargs: object) -> Completed:
        write_outputs(command)
        return Completed(status)

    remove_entry = browl.outbox.remove_entry
    loop = asyncio.get_running_loop()

    def cancelled_remove(path: Path) -> None:
        if path.name == "o.imports.json":
            cancel_from_thread(loop, task)
        remove_entry(path)

    monkeypatch.setattr(browl.ofn, "run_process", run_process)
    monkeypatch.setattr(browl.outbox, "remove_entry", cancelled_remove)
    task = asyncio.create_task(convert_ofn(tmp_path / "o.ofn", tmp_path / "o.ttl", make_settings()))
    with pytest.raises(asyncio.CancelledError):
        await task
    assert left(tmp_path) == []


async def test_failed_removal_clears_outbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, data_dir: Path) -> None:
    """Check that a failed conversion whose listing can't be removed still empties the outbox (#314)."""

    async def run_process(command: list[str], **kwargs: object) -> Completed:
        write_outputs(command)
        return Completed(1)

    remove_entry = browl.outbox.remove_entry

    def failing_remove(path: Path) -> None:
        if path.name == "o.imports.json":
            raise PermissionError(path)
        remove_entry(path)

    monkeypatch.setattr(browl.ofn, "run_process", run_process)
    monkeypatch.setattr(browl.outbox, "remove_entry", failing_remove)
    with pytest.raises(PermissionError):
        await convert_ofn(tmp_path / "o.ofn", tmp_path / "o.ttl", make_settings())
    assert left(tmp_path) == []
