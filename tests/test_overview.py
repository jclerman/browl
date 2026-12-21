"""Tests for the Overview tab's panels when their data can't be read: the page still works, the log has why."""

import asyncio
import dataclasses
import logging
import re
import sqlite3
import threading
from collections.abc import Iterator

import httpx2
import jpype
import pytest
from pydantic import TypeAdapter, ValidationError

import browl.axioms
import browl.lookup
import browl.overview
from browl import owl
from browl.annotations import AnnotationGroup, IRIValue
from browl.axioms import Fragment, fetch_fragment
from browl.enums import EntityKind, EntityType, JobStage, RenderPanel
from browl.frames import frame_groups
from browl.fuseki import CONSTRUCT_MAX_BYTES, UNION_GRAPHS, FusekiClient, SparqlError, filled_query
from browl.jobs import JobState
from browl.jobtypes import ImportResult
from browl.links import EntityLink
from browl.loading import dataset_name
from browl.overview import ReadAnnotations, ReadAxioms
from browl.rdf import IRI, OWL, RDF, RDFS, RDFSyntaxError
from browl.render import FailureKey, Reply, WorkerLostError
from tests.helpers import (
    LocalRenderer,
    TestClient,
    derived_stage,
    make_app,
    no_axioms,
    no_value_annotations,
    sent_query,
)

pytestmark = pytest.mark.usefixtures("data_dir")

ENTITY_IRI = IRI("http://example.org/onto#A")
MESSAGE = "The axioms can't be shown just now."
ANNOTATIONS_MESSAGE = "The annotations can't be shown just now."
PANEL = {"path": "/onto", "fragment": "A", "panel": "1"}


def fuseki_error(request: httpx2.Request) -> httpx2.Response:
    """Answer every query as Fuseki does one that fails."""
    return httpx2.Response(500, text="Error 500: Server Error")


@pytest.fixture
def client() -> Iterator[TestClient]:
    """Yield a test client for an app whose Fuseki fails every query, with the entity loaded."""
    app = make_app(httpx2.MockTransport(fuseki_error))
    with TestClient(app) as test_client:
        app.state.jobs.register(JobStage.PRE_CACHING, derived_stage([(ENTITY_IRI, EntityType.CLASS)]))
        test_client.call(app.state.jobs.start)
        test_client.call(app.state.jobs.wait)
        yield test_client


@pytest.fixture
def no_annotations(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the annotations panel's fetch find none, without a query, so tests of the axioms panel see only its own."""

    async def fetched(*args: object) -> list[object]:
        return []

    monkeypatch.setattr(browl.overview, "fetch_annotations", fetched)
    monkeypatch.setattr(browl.overview, "fetch_value_annotations", no_value_annotations)


def test_query_fails(client: TestClient, caplog: pytest.LogCaptureFixture) -> None:
    """Check that failed queries fail only the panels: the page shows a message for each, and the log the errors."""
    with caplog.at_level(logging.ERROR, logger="browl.overview"):
        page = client.get("/_browl/hash", params={"path": "/onto", "fragment": "A"})
    assert page.status_code == 200
    assert MESSAGE in page.text
    assert ANNOTATIONS_MESSAGE in page.text
    assert "Error 500" not in page.text
    assert sorted(record.getMessage() for record in caplog.records) == [
        f"Couldn't show the annotations of {ENTITY_IRI}",
        f"Couldn't show the axioms of {ENTITY_IRI}",
    ]
    assert all(record.exc_info is not None for record in caplog.records)
    assert "Error 500: Server Error" in caplog.text


@pytest.mark.parametrize(
    "error", [SparqlError("the annotations failed"), RDFSyntaxError("not a valid IRI")], ids=["query", "iri"]
)
def test_annotations_fail_alone(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, error: Exception
) -> None:
    """Check that a failed annotations query, or an invalid IRI, leaves the axioms panel alone."""

    async def failed(*args: object) -> list[object]:
        raise error

    monkeypatch.setattr(browl.overview, "_read_axioms", no_axioms)
    monkeypatch.setattr(browl.overview, "fetch_annotations", failed)
    monkeypatch.setattr(browl.overview, "fetch_value_annotations", no_value_annotations)
    with caplog.at_level(logging.ERROR, logger="browl.overview"):
        page = client.get("/_browl/hash", params=PANEL)
    assert page.status_code == 200
    assert ANNOTATIONS_MESSAGE in page.text
    assert MESSAGE not in page.text
    [record] = caplog.records
    assert record.getMessage() == f"Couldn't show the annotations of {ENTITY_IRI}"


def test_axioms_fail_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that the annotations, and their links, still show when the axioms are too many (DESIGN.md §2.8)."""
    prop = IRI("http://example.org/onto#note")

    async def too_many(*args: object) -> ReadAxioms:
        return ReadAxioms(None, too_many=True)

    async def fetched(*args: object) -> list[object]:
        return [(prop, IRIValue(iri=ENTITY_IRI))]

    monkeypatch.setattr(browl.overview, "_read_axioms", too_many)
    monkeypatch.setattr(browl.overview, "fetch_annotations", fetched)
    monkeypatch.setattr(browl.overview, "fetch_value_annotations", no_value_annotations)
    app = make_app()
    with TestClient(app) as test_client:
        entities = [(ENTITY_IRI, EntityType.CLASS), (prop, EntityType.ANNOTATION_PROPERTY)]
        app.state.jobs.register(JobStage.PRE_CACHING, derived_stage(entities))
        test_client.call(app.state.jobs.start)
        test_client.call(app.state.jobs.wait)
        page = test_client.get("/_browl/hash", params=PANEL).text
    assert "This entity has too many axioms to show here." in page
    assert '<dt><a href="/onto#note">' in page
    assert '<dd><a href="/onto#A">' in page


def test_frame(no_annotations: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check the axioms panel's frame: sections and their lines, the class's implied equivalents linked and marked."""
    a, b, c, d = (owl.Entity(kind=EntityKind.CLASS, iri=IRI(f"{ENTITY_IRI}{name}")) for name in ("", "B", "C", "D"))

    async def axioms(*args: object) -> ReadAxioms:
        return ReadAxioms([owl.SubClassOf(sub=a, super=b), owl.EquivalentClasses(members=(a, c))])

    monkeypatch.setattr(browl.overview, "_read_axioms", axioms)
    app = make_app()
    with TestClient(app) as test_client:
        entities = [(each.iri, EntityType.CLASS) for each in (a, b, c, d)]
        stage = derived_stage(
            entities, names={c.iri: ("cee", None), d.iri: ("dee", None)}, equivalence_groups=[[a.iri, c.iri, d.iri]]
        )
        app.state.jobs.register(JobStage.PRE_CACHING, stage)
        test_client.call(app.state.jobs.start)
        test_client.call(app.state.jobs.wait)
        page = test_client.get("/_browl/hash", params=PANEL).text
    assert re.search(r'<dt>SubClass Of</dt>\s*<dd dir="ltr"><a href="/onto#AB">', page)
    implied = '<dd dir="ltr"><a href="/onto#AD"><bdi>dee</bdi></a> <small class="implied">(implied)</small></dd>'
    assert re.search(rf'<dt>Equivalent To</dt>\s*<dd dir="ltr"><a href="/onto#AC">.*</dd>\s*{re.escape(implied)}', page)
    assert page.count("(implied)") == 1  # not C, which an axiom states
    assert "more equivalents" not in page


@pytest.mark.parametrize(
    ("viewed", "cap", "implied", "more"), [("C", 5, 2, False), ("C", 1, 1, True), ("B", 5, 0, False)]
)
def test_implied_equivalents(
    no_annotations: None, monkeypatch: pytest.MonkeyPatch, viewed: str, cap: int, implied: int, more: bool
) -> None:
    """Check a class's implied equivalents: on a member that isn't the representative, cut at the cap, or none."""
    monkeypatch.setattr(browl.overview, "_read_axioms", no_axioms)
    monkeypatch.setattr(browl.overview, "MAX_EQUIVALENTS", cap)
    a, b, c, d = (f"{ENTITY_IRI}{name}" for name in ("", "B", "C", "D"))
    app = make_app()
    with TestClient(app) as test_client:
        stage = derived_stage([(each, EntityType.CLASS) for each in (a, b, c, d)], equivalence_groups=[[a, c, d]])
        app.state.jobs.register(JobStage.PRE_CACHING, stage)
        test_client.call(app.state.jobs.start)
        test_client.call(app.state.jobs.wait)
        page = test_client.get("/_browl/hash", params={**PANEL, "fragment": f"A{viewed}"}).text
    assert page.count("(implied)") == implied
    assert ("This class has more equivalents than can be shown here." in page) == more
    assert f'href="/onto#A{viewed}"' not in page  # not itself


def test_usage_tab_untouched(client: TestClient, caplog: pytest.LogCaptureFixture) -> None:
    """Check that the Usage tab doesn't fetch the axioms."""
    page = client.get("/_browl/hash", params={"path": "/onto", "fragment": "A", "tab": "usage"})
    assert page.status_code == 200
    assert MESSAGE not in page.text
    assert not [record for record in caplog.records if record.name == "browl.overview"]


def test_fragment_error(
    jvm: None,
    no_annotations: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Check that a fragment the OWLAPI can't parse fails only the axioms panel, and its parser's error is logged."""

    async def fetched(*args: object, **kwargs: object) -> Fragment:
        return Fragment(b"<http://example.org/onto#A> <http://exa\n")

    monkeypatch.setattr(browl.overview, "fetch_fragment", fetched)
    with caplog.at_level(logging.ERROR, logger="browl.overview"):
        page = client.get("/_browl/hash", params={"path": "/onto", "fragment": "A", "panel": "1"})
    assert page.status_code == 200
    assert MESSAGE in page.text
    assert "parse" not in page.text
    [record] = [record for record in caplog.records if record.name == "browl.overview"]
    assert f"Couldn't show the axioms of {ENTITY_IRI}: \"the OWLAPI couldn't parse the fragment" in record.getMessage()
    assert len([record for record in caplog.records if record.name == "browl.render_worker"]) == 1  # in full
    assert "FragmentError: the OWLAPI couldn't parse the fragment" in caplog.text
    assert "Detailed logs:" in caplog.text  # the Java exception's, with its parsers' errors
    assert "Stack trace:" in caplog.text


def test_annotations_unreadable(
    jvm: None,
    no_annotations: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Check that a fragment the OWLAPI can't read with its annotations is read again without them, with a note."""
    axioms = f"<{ENTITY_IRI}> <{RDF}type> <{OWL}Class> .\n<{ENTITY_IRI}> <{RDFS}subClassOf> <{OWL}Thing> .\n"

    async def fetched(*args: object, **kwargs: object) -> Fragment:
        return Fragment(axioms.encode(), b"_:ax <http://exa\n")

    monkeypatch.setattr(browl.overview, "fetch_fragment", fetched)
    with caplog.at_level(logging.ERROR, logger="browl.overview"):
        page = client.get("/_browl/hash", params=PANEL)
    assert page.status_code == 200
    assert MESSAGE not in page.text
    assert "owl:Thing" in page.text
    assert "These axioms' annotations can't be shown just now." in page.text
    [record] = [record for record in caplog.records if record.name == "browl.overview"]
    assert "without their annotations, which couldn't be read: \"the OWLAPI couldn't parse" in record.getMessage()


def test_java_error(
    jvm: None,
    no_annotations: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Check that any other Java exception, here from the conversion, fails only the axioms panel, and is logged."""

    async def fetched(*args: object, **kwargs: object) -> Fragment:
        return Fragment(f"<{ENTITY_IRI}> <{RDF}type> <{OWL}Class> .\n".encode())

    def fail(axioms: object) -> None:
        raise jpype.JClass("java.lang.IllegalStateException")("the conversion broke")

    monkeypatch.setattr(browl.overview, "fetch_fragment", fetched)
    monkeypatch.setattr(browl.axioms, "convert_axioms", fail)
    with caplog.at_level(logging.ERROR, logger="browl.overview"):
        page = client.get("/_browl/hash", params=PANEL)
    assert page.status_code == 200
    assert MESSAGE in page.text
    assert "broke" not in page.text
    [record] = [record for record in caplog.records if record.name == "browl.overview"]
    assert "the OWLAPI failed on the fragment" in record.getMessage()
    assert "FragmentError: the OWLAPI failed on the fragment" in caplog.text
    assert "IllegalStateException: the conversion broke" in caplog.text


def test_rdf_syntax_error(
    no_annotations: None, client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Check that an IRI the fetch finds invalid fails only the axioms panel, and is logged."""
    error = RDFSyntaxError("not a valid IRI")

    async def fetched(*args: object, **kwargs: object) -> bytes:
        raise error

    monkeypatch.setattr(browl.overview, "fetch_fragment", fetched)
    with caplog.at_level(logging.ERROR, logger="browl.overview"):
        page = client.get("/_browl/hash", params=PANEL)
    assert page.status_code == 200
    assert MESSAGE in page.text
    assert str(error) not in page.text
    [record] = caplog.records
    assert record.exc_info is not None and record.exc_info[1] is error


def test_escaped_illegal_iri(no_annotations: None, caplog: pytest.LogCaptureFixture) -> None:
    """Check that a stored IRI with an escaped illegal character, which Jena writes escaped, fails only the panel."""

    def fuseki(request: httpx2.Request) -> httpx2.Response:
        line = f"<{ENTITY_IRI}> <http://example.org/p> <http://example.org/a\\u0020b> .\n"
        return httpx2.Response(200, text=line, headers={"Content-Type": "application/n-triples"})

    app = make_app(httpx2.MockTransport(fuseki))
    with TestClient(app) as test_client:
        app.state.jobs.register(JobStage.PRE_CACHING, derived_stage([(ENTITY_IRI, EntityType.CLASS)]))
        test_client.call(app.state.jobs.start)
        test_client.call(app.state.jobs.wait)
        with caplog.at_level(logging.ERROR, logger="browl.overview"):
            page = test_client.get("/_browl/hash", params=PANEL)
    assert page.status_code == 200
    assert MESSAGE in page.text
    assert len(caplog.records) == 1
    assert "not a valid IRI: 'http://example.org/a b'" in caplog.text


@pytest.mark.parametrize("failure", ["too-large", "deadline"])
def test_render_failure(no_annotations: None, caplog: pytest.LogCaptureFixture, failure: str) -> None:
    """Check that an input past `RENDER_MAX_BYTES` has too many axioms, without a worker, unlike a failed render's.

    A failed render's panel says it can't be shown. Either is logged with the entity's IRI.
    """
    line = f"<{ENTITY_IRI}> <{RDFS}subClassOf> <{OWL}Thing> .\n"
    calls: list[bytes] = []

    class Failing(LocalRenderer):
        async def call(self, request: bytes) -> Reply:
            calls.append(request)
            raise WorkerLostError("the render took longer than its deadline, 3.0 s")

    def fuseki(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, text=line, headers={"Content-Type": "application/n-triples"})

    app = make_app(
        httpx2.MockTransport(fuseki),
        settings={"RENDER_MAX_BYTES": str(len(line) - 1 if failure == "too-large" else 1000)},
    )
    with TestClient(app) as test_client:
        app.state.renderer = Failing()
        app.state.jobs.register(JobStage.PRE_CACHING, derived_stage([(ENTITY_IRI, EntityType.CLASS)]))
        test_client.call(app.state.jobs.start)
        test_client.call(app.state.jobs.wait)
        generation = ready_state(test_client).generation
        assert generation is not None
        with caplog.at_level(logging.WARNING, logger="browl.overview"):
            page = test_client.get("/_browl/hash", params=PANEL)
    assert page.status_code == 200
    record = [record for record in caplog.records if record.name == "browl.overview"][-1]
    assert ENTITY_IRI in record.getMessage()
    if failure == "too-large":
        assert "This entity has too many axioms to show here." in page.text
        assert "too large" in record.getMessage()
        assert not calls
    else:
        assert MESSAGE in page.text
        assert "deadline" in record.getMessage() and record.levelname == "ERROR"
        key = FailureKey(
            generation, ENTITY_IRI, RenderPanel.OVERVIEW
        )  # and again without the annotations, which the line is too
        assert app.state.renderer.failures._strikes == {key: 1, key._replace(without_annotations=True): 1}
        assert len(calls) == 2


def test_annotated_fragment_loses_worker(
    jvm: None, no_annotations: None, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Check that a fragment whose annotations lose the worker is read again without them, under a key of its own.

    So a crafted annotation that kills its worker hides only the annotations, not the entity's axioms.
    """
    axioms = f"<{ENTITY_IRI}> <{RDF}type> <{OWL}Class> .\n<{ENTITY_IRI}> <{RDFS}subClassOf> <{OWL}Thing> .\n"
    annotation = "_:ax <http://example.org/crafted> <http://example.org/x> .\n"

    async def fetched(*args: object, **kwargs: object) -> Fragment:
        return Fragment(axioms.encode(), annotation.encode())

    class Killed(LocalRenderer):
        async def call(self, request: bytes) -> Reply:
            if b"crafted" in request:
                raise WorkerLostError("the worker ended with exit status -9")
            return await super().call(request)

    monkeypatch.setattr(browl.overview, "fetch_fragment", fetched)
    renderer = client.app.state.renderer = Killed()
    page = client.get("/_browl/hash", params=PANEL)
    assert page.status_code == 200
    assert MESSAGE not in page.text
    assert "owl:Thing" in page.text
    assert "These axioms' annotations can't be shown just now." in page.text
    [key] = renderer.failures._strikes
    assert (key.iri, key.without_annotations) == (ENTITY_IRI, False)


def ready_state(client: TestClient) -> JobState:
    """Return the client's app's job state, with its generation ready."""
    state: JobState = client.call(client.app.state.jobs.current)
    assert state.ready_generation is not None and state.generation == state.ready_generation
    return state


def record_fetches(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, tuple[str, ...]]]:
    """Make the panel's fetch fail, recording the dataset and default graphs of each call."""
    fetches = []

    async def fetched(
        sparql: object, dataset: str, iri: str, graphs: tuple[str, ...] = (), max_bytes: int = 0
    ) -> bytes:
        fetches.append((dataset, graphs))
        raise SparqlError("recorded")

    monkeypatch.setattr(browl.overview, "fetch_fragment", fetched)
    return fetches


def test_one_generation(no_annotations: None, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that the panel reads the generation the page found its entity in, though a newer one is ready since."""
    state = ready_state(client)
    assert state.generation is not None and state.ready_generation is not None
    newer = dataclasses.replace(state, generation=state.generation + 1, ready_generation=state.ready_generation + 1)
    found = False
    find = browl.lookup._find
    current = client.app.state.jobs.current

    def found_then_newer(connection: sqlite3.Connection, path: str, fragment: str | None) -> browl.lookup._Found:
        nonlocal found
        found = True
        return find(connection, path, fragment)

    async def state_now() -> JobState:
        return newer if found else await current()

    monkeypatch.setattr(browl.lookup, "_find", found_then_newer)
    monkeypatch.setattr(client.app.state.jobs, "current", state_now)
    fetches = record_fetches(monkeypatch)
    page = client.get("/_browl/hash", params=PANEL)
    assert page.status_code == 200
    assert [dataset for dataset, _ in fetches] == [dataset_name(state.ready_generation)]


@pytest.mark.parametrize(
    ("imports", "newer_job", "graphs"),
    [
        ((), False, ()),
        ((ImportResult("http://example.org/dropped", reason="not allowed"),), False, ()),
        ((ImportResult("http://example.org/loaded", triples=3),), False, UNION_GRAPHS),
        ((), True, UNION_GRAPHS),  # a newer job's imports aren't the ready generation's
    ],
    ids=["no-imports", "dropped-import", "loaded-import", "newer-job"],
)
def test_default_graphs(
    no_annotations: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    imports: tuple[ImportResult, ...],
    newer_job: bool,
    graphs: tuple[str, ...],
) -> None:
    """Check that the panel's queries see the imports when the ready generation has any, or may have."""
    state = ready_state(client)
    assert state.generation is not None
    changed = dataclasses.replace(state, imports=imports, generation=state.generation + newer_job)

    async def state_now() -> JobState:
        return changed

    monkeypatch.setattr(client.app.state.jobs, "current", state_now)
    fetches = record_fetches(monkeypatch)
    assert client.get("/_browl/hash", params=PANEL).status_code == 200
    assert [each for _, each in fetches] == [graphs]


@pytest.mark.anyio
async def test_failed_query_cancels_other() -> None:
    """Check that when one of the fragment's two first queries fails, the other is cancelled, and the error raised."""
    started, cancelled = asyncio.Event(), asyncio.Event()
    symmetric = filled_query(browl.axioms._SYMMETRIC, {"$entity": f"<{ENTITY_IRI}>"})

    async def fuseki(request: httpx2.Request) -> httpx2.Response:
        await request.aread()
        query = sent_query(request)[0]
        if query == symmetric:  # hangs; the others fail
            started.set()
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                cancelled.set()
                raise
        await started.wait()
        return httpx2.Response(500, text="Error 500: Server Error")

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(fuseki), base_url="http://fuseki") as http:
        with pytest.raises(SparqlError):
            await fetch_fragment(FusekiClient(http), "ds", ENTITY_IRI, max_bytes=CONSTRUCT_MAX_BYTES)
        assert cancelled.is_set()


def test_too_many(no_annotations: None, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a fragment that mentions too many IRIs isn't fetched further, and the panel says so."""
    queries = []

    def fuseki(request: httpx2.Request) -> httpx2.Response:
        queries.append(request)
        line = f"<{ENTITY_IRI}> <http://example.org/p> <http://example.org/o> .\n"
        return httpx2.Response(200, text=line, headers={"Content-Type": "application/n-triples"})

    monkeypatch.setattr(browl.axioms, "MAX_FRAGMENT_IRIS", 2)
    app = make_app(httpx2.MockTransport(fuseki))
    with TestClient(app) as test_client:
        app.state.jobs.register(JobStage.PRE_CACHING, derived_stage([(ENTITY_IRI, EntityType.CLASS)]))
        test_client.call(app.state.jobs.start)
        test_client.call(app.state.jobs.wait)
        with caplog.at_level(logging.WARNING, logger="browl.overview"):
            page = test_client.get("/_browl/hash", params=PANEL)
    assert page.status_code == 200
    assert "This entity has too many axioms to show here." in page.text
    assert MESSAGE not in page.text
    assert len(queries) == 3  # the fragment's three, not the types query
    [record] = caplog.records
    assert record.getMessage() == f"Not showing the axioms of {ENTITY_IRI}: the fragment mentions 3 IRIs, more than 2"


def test_panel_json() -> None:
    """Check that a panel's axioms serialize with their fields, which typing them as the base `Axiom` would drop."""
    a, b = (owl.Entity(kind=EntityKind.CLASS, iri=IRI(f"{ENTITY_IRI}{name}")) for name in "12")
    groups = frame_groups([owl.SubClassOf(sub=a, super=b)], a.iri, [IRI(f"{ENTITY_IRI}3")], str)
    panel = browl.overview.AxiomsPanel(groups=groups)
    adapter = TypeAdapter(browl.overview.AxiomsPanel)
    assert adapter.validate_json(adapter.dump_json(panel)) == panel


def test_overview_json() -> None:
    """Check that the Overview tab's data round-trips through JSON: both panels, and its links."""
    prop = IRI(f"{ENTITY_IRI}p")
    group = AnnotationGroup(property=prop, values=(IRIValue(iri=ENTITY_IRI),))
    overview = browl.overview.Overview(
        annotations=browl.overview.AnnotationsPanel(groups=[group]),
        axioms=browl.overview.AxiomsPanel(groups=None, too_many=True),
        links={
            ENTITY_IRI: EntityLink(ENTITY_IRI, "A", "/onto#A"),
            prop: EntityLink(prop, prop, None),
        },
    )
    assert browl.overview.Overview.model_validate_json(overview.model_dump_json()) == overview


def test_panels_checked() -> None:
    """Check that the panels' models validate their data and are frozen."""
    with pytest.raises(ValidationError):
        browl.overview.AnnotationsPanel.model_validate({"groups": ["not a group"]})
    panel = browl.overview.AxiomsPanel(groups=None)
    with pytest.raises(ValidationError):
        panel.too_many = True  # type: ignore[misc]  # the model is frozen: the assignment is meant to fail


def test_panels_read_concurrently(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that the two panels' data are read at the same time: each read waits for the other to start."""
    annotations_started, axioms_started = asyncio.Event(), asyncio.Event()

    async def read_annotations(*args: object) -> ReadAnnotations:
        annotations_started.set()
        async with asyncio.timeout(5):
            await axioms_started.wait()
        return ReadAnnotations([])

    async def read_axioms(*args: object) -> ReadAxioms:
        axioms_started.set()
        async with asyncio.timeout(5):
            await annotations_started.wait()
        return ReadAxioms([])

    monkeypatch.setattr(browl.overview, "read_annotations", read_annotations)
    monkeypatch.setattr(browl.overview, "_read_axioms", read_axioms)
    page = client.get("/_browl/hash", params=PANEL)
    assert page.status_code == 200
    assert page.text.count('<p class="note">None.</p>') == 2


def test_unexpected_error_cancels_other(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that an unexpected error reading one panel cancels the other's read, and is raised itself."""
    started = asyncio.Event()
    cancelled = threading.Event()

    async def read_annotations(*args: object) -> ReadAnnotations:
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return ReadAnnotations([])

    async def read_axioms(*args: object) -> ReadAxioms:
        await started.wait()
        raise RuntimeError("unexpected")

    monkeypatch.setattr(browl.overview, "read_annotations", read_annotations)
    monkeypatch.setattr(browl.overview, "_read_axioms", read_axioms)
    with pytest.raises(RuntimeError, match="unexpected"):
        client.get("/_browl/hash", params=PANEL)
    assert cancelled.is_set()
