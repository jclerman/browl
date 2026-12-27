"""Tests for what's served while a load runs or after one fails, and for deleting what no load needs (P-86)."""

import asyncio
import dataclasses
import logging
import shutil
import sqlite3
import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import httpx2
import pytest
from fastapi import FastAPI
from starlette.types import Receive, Scope, Send

import browl.app
import browl.generations
from browl.enums import EntityType, JobStage, SiteState
from browl.generations import OTHER_WORKERS_S
from browl.jobs import (
    INTERRUPTED_BY_RESTART,
    INTERRUPTED_BY_SHUTDOWN,
    JOB_LOCK,
    STATE_DB,
    STATE_TTL_S,
    JobContext,
    JobLock,
    JobState,
    JobStore,
    StageFunction,
)
from browl.jobtypes import ImportResult, StageError
from browl.loading import dataset_name
from browl.outbox import OUTBOX_DIR
from browl.requests_in_progress import RequestsInProgress, TrackRequests
from browl.usage_tables import UsageTables, table_path
from tests.helpers import (
    WAIT_S,
    TestClient,
    derived_stage,
    empty_fuseki,
    make_app,
    served_load,
    until,
    until_sync,
)

UPLOAD = "/_browl/admin/upload"
STATUS = "/_browl/admin/status"
PAGE = "/onto"
TURTLE = b"@prefix ex: <http://example.org/> .\nex:a ex:p ex:b .\n"
STARTED = datetime(2026, 1, 2, tzinfo=UTC)

STAGES = [JobStage.IMPORTS, JobStage.REASONING, JobStage.LOADING, JobStage.PRE_CACHING]
"""The stages after the upload, in order."""

EVERYTHING = {"stores", "derived", "usages", "uploads"}
"""The kinds of files a generation has (`on_disk`)."""


class DiskFuseki:
    """A Fuseki with no data, whose datasets are directories in `base`, as the real one's stores are.

    Attributes:
        down: Whether it refuses connections.
    """

    def __init__(self, base: Path) -> None:
        """Serve the datasets there are."""
        self.databases = base / "databases"
        self.databases.mkdir(parents=True)
        self.down = False
        self.transport = httpx2.MockTransport(self.handle)

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        """Answer the admin protocol, and queries as `empty_fuseki` does."""
        if self.down:
            raise httpx2.ConnectError("refused", request=request)
        path = request.url.path
        if path == "/$/datasets" and request.method == "GET":
            names = [{"ds.name": f"/{each.name}"} for each in self.databases.iterdir()]
            return httpx2.Response(200, json={"datasets": names})
        if path.startswith("/$/datasets/") and request.method == "DELETE":
            shutil.rmtree(self.databases / path.rpartition("/")[2])
            return httpx2.Response(200)
        return empty_fuseki(request)

    def add(self, generation: int) -> None:
        """Add a generation's dataset."""
        (self.databases / dataset_name(generation)).mkdir()


@pytest.fixture
def disk(tmp_path: Path) -> DiskFuseki:
    """Return a Fuseki whose stores are on disk."""
    return DiskFuseki(tmp_path / "fuseki")


def loading_app(disk: DiskFuseki) -> FastAPI:
    """Return an app whose load jobs make a store and a derived database, with the ontology's page at `PAGE`."""
    app = make_app(disk.transport, settings={"FUSEKI_BASE": str(disk.databases.parent)})

    async def store(context: JobContext) -> None:
        disk.add(context.generation)
        context.triples = 100 + context.generation
        context.imports = [ImportResult(f"http://example.org/import{context.generation}", triples=1)]

    app.state.stand_ins = {JobStage.LOADING: store, JobStage.PRE_CACHING: with_page}
    return app


async def with_page(context: JobContext) -> None:
    """Build a derived database with the ontology's page, whose title names the generation, and a usage table's file."""
    entities = [("http://example.org/onto", EntityType.ONTOLOGY)]
    title = f"Title {context.generation}"
    await derived_stage(ontology_iri=entities[0][0], title=title)(context)
    table = table_path(context.settings.data_dir, context.generation)
    table.parent.mkdir(exist_ok=True)
    table.write_text("")


@pytest.fixture
def app(disk: DiskFuseki, data_dir: Path) -> FastAPI:
    """Return `loading_app`'s app."""
    return loading_app(disk)


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    """Yield a client for the running app."""
    with TestClient(app) as client:
        yield client


def load(client: TestClient, stages: Mapping[JobStage, StageFunction] = {}, **fields: str) -> JobState:
    """Upload an ontology and run its load, these stages' work after the stand-ins', and return the state."""
    jobs = client.app.state.jobs
    stand_ins: Mapping[JobStage, StageFunction] = client.app.state.stand_ins

    def both(stage: JobStage) -> StageFunction:
        async def run(context: JobContext) -> None:
            for function in (stand_ins.get(stage), stages.get(stage)):
                if function is not None:
                    await function(context)

        return run

    for stage in STAGES:
        jobs.register(stage, both(stage))
    client.post(UPLOAD, data={"reasoner": "none", **fields}, files={"ontology": ("o.ttl", TURTLE)})
    client.call(jobs.wait)
    state: JobState = jobs.state
    return state


def on_disk(data_dir: Path, disk: DiskFuseki) -> dict[int, set[str]]:
    """Return what each generation has on the volumes, by kind, for those that have anything."""
    found: dict[int, set[str]] = {}
    for kind, paths in {
        "stores": disk.databases.glob("gen-*"),
        "derived": (data_dir / "derived").glob("*.*"),
        "usages": (data_dir / "usages").glob("*.sqlite3*"),
        "uploads": (path for path in (data_dir / "uploads").glob("*") if path.name != OUTBOX_DIR),
    }.items():
        for path in paths:
            found.setdefault(int(path.name.removeprefix("gen-").partition(".")[0]), set()).add(kind)
    return found


def make_files(data_dir: Path, disk: DiskFuseki, generation: int, kinds: set[str] = EVERYTHING) -> None:
    """Leave files of these kinds for a generation, as a load that stopped does."""
    if "stores" in kinds:
        disk.add(generation)
    for kind, name in [
        ("derived", f"{generation}.sqlite3.tmp"),
        ("usages", f"{generation}.sqlite3.scratch.tmp"),
        ("uploads", f"{generation}/ontology.ttl"),
    ]:
        if kind in kinds:
            path = data_dir / kind / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("left")


def status(client: TestClient) -> str:
    """Return the admin status, with whitespace collapsed."""
    return " ".join(client.get(STATUS).text.split())


def test_served_while_loading(client: TestClient, data_dir: Path, disk: DiskFuseki) -> None:
    """Check that in every stage of a load, the pages, search, downloads and API are the previous ontology's.

    The home page has its counts and imports. Once the load is ready, they're the new one's, and the old one is deleted.
    """
    load(client)
    paths = [PAGE, "/_browl/search?q=x", "/_browl/download/served", "/_browl/api/v1/ontology", "/_browl/tree/classes"]
    seen: list[JobStage | None] = []

    def answers() -> list[tuple[int, bytes]]:
        return [(response.status_code, response.content) for response in map(client.get, paths)]

    before = answers()
    assert {code for code, _ in before} == {200}
    assert b"101 in the ontology" in before[0][1] and b"import1" in before[0][1]
    assert b"sha256" in before[3][1]

    async def look(context: JobContext) -> None:
        assert await asyncio.to_thread(answers) == before
        assert client.app.state.jobs.state.site is SiteState.AVAILABLE
        seen.append(client.app.state.jobs.state.stage)

    state = load(client, dict.fromkeys(STAGES, look))
    assert state.reason is None
    assert seen == STAGES
    after = client.get(PAGE).text
    assert "Title 2" in after and "102 in the ontology" in after and "import2" in after and "import1" not in after
    assert on_disk(data_dir, disk) == {2: EVERYTHING}


def test_status_as_json(client: TestClient) -> None:
    """Check that a client that asks for JSON, as `browl demo`, can follow its own load while another is served."""
    accept = {"Accept": "application/json"}

    def status_now() -> dict[str, object]:
        response = client.get(STATUS, headers=accept)
        assert response.headers["Cache-Control"] == "no-store"
        fields: dict[str, object] = response.json()
        return fields

    none: dict[str, object] = {"stage": None, "failed_stage": None, "reason": None, "served_generation": None}
    assert status_now() == {"generation": None, "running": False, **none}
    load(client)
    ready = {"generation": 1, "stage": "ready", "running": False, "served_generation": 1}
    assert status_now() == {**none, **ready}
    seen: list[dict[str, object]] = []

    async def fail(context: JobContext) -> None:
        seen.append(await asyncio.to_thread(status_now))
        raise StageError("boom")

    client.app.state.jobs.register(JobStage.REASONING, fail)
    response = client.post(
        UPLOAD,
        data={"reasoner": "none"},
        files={"ontology": ("o.ttl", TURTLE)},
        headers=accept,
        follow_redirects=False,
    )
    assert (response.status_code, response.headers["Location"], response.json()) == (303, UPLOAD, {"generation": 2})
    client.call(client.app.state.jobs.wait)
    latest = {"generation": 2, "stage": "reasoning", "served_generation": 1}
    assert seen == [{**none, **latest, "running": True}]
    assert status_now() == {**latest, "running": False, "failed_stage": "reasoning", "reason": "boom"}


def test_first_load(client: TestClient, data_dir: Path, disk: DiskFuseki) -> None:
    """Check that a first load shows "loading", then "not available" if it fails, leaving nothing."""

    async def fail(context: JobContext) -> None:
        response = await asyncio.to_thread(client.get, PAGE)
        assert (response.status_code, "Retry-After" in response.headers) == (503, True)
        raise StageError("boom")

    assert load(client, {JobStage.PRE_CACHING: fail}).reason == "boom"
    response = client.get(PAGE)
    assert response.status_code == 503 and "<h1>Not available</h1>" in response.text
    assert "The site serves no ontology." in status(client)
    assert on_disk(data_dir, disk) == {}


@pytest.mark.parametrize("stop_serving", [False, True], ids=["keep serving", "stop serving"])
@pytest.mark.parametrize("stage", STAGES)
def test_failed_load(client: TestClient, data_dir: Path, disk: DiskFuseki, stage: JobStage, stop_serving: bool) -> None:
    """Check that a load failing in any stage deletes all it wrote, and leaves the previous one served.

    One that may stop the serving does so only from its loading stage on, when nothing is served once it fails. A
    restart changes neither.
    """
    load(client)
    (data_dir / "uploads" / OUTBOX_DIR / "left.ttl").write_text("left")
    down = stop_serving and stage in (JobStage.LOADING, JobStage.PRE_CACHING)

    async def fail(context: JobContext) -> None:
        response = await asyncio.to_thread(client.get, PAGE)
        assert response.status_code == (503 if down else 200)
        make_partial(context)
        raise StageError("boom")

    def make_partial(context: JobContext) -> None:
        for name in ("derived/2.sqlite3.tmp", f"uploads/{OUTBOX_DIR}/partial.ttl"):
            (data_dir / name).write_text("left")

    state = load(client, {stage: fail}, stop_serving=str(stop_serving).lower())
    assert (state.failed_stage, state.reason, state.stop_serving) == (stage, "boom", stop_serving)
    left = {} if down else {1: EVERYTHING}
    assert on_disk(data_dir, disk) == left
    assert list((data_dir / "uploads" / OUTBOX_DIR).iterdir()) == []
    line = "The site serves no ontology." if down else "The site still serves load 1 (<code>o.ttl</code>)."
    assert line in status(client)
    assert client.get(PAGE).status_code == (503 if down else 200)
    with TestClient(loading_app(disk)) as restarted:
        assert restarted.app.state.jobs.state == state
        assert restarted.get(PAGE).status_code == (503 if down else 200)
        assert on_disk(data_dir, disk) == left
        assert load(restarted).ready_generation == 3
        assert on_disk(data_dir, disk) == {3: EVERYTHING}


@pytest.mark.parametrize("stop_serving", [False, True], ids=["keep serving", "stop serving"])
def test_failed_upload(client: TestClient, data_dir: Path, disk: DiskFuseki, stop_serving: bool) -> None:
    """Check that an upload that fails once its job has started leaves the previous load served, and no files."""
    load(client)
    fields = {"reasoner": "none", "stop_serving": str(stop_serving).lower()}
    form = httpx2.Request("POST", "http://x", data=fields, files={"ontology": ("o.ttl", TURTLE * 999)})
    cut_short = form.read()[:-200]
    headers = {"Content-Type": form.headers["Content-Type"]}
    assert client.post(UPLOAD, content=cut_short, headers=headers).status_code == 400
    state = client.app.state.jobs.state
    assert (state.generation, state.failed_stage, state.site) == (2, JobStage.UPLOADING, SiteState.AVAILABLE)
    assert client.get(PAGE).status_code == 200
    assert on_disk(data_dir, disk) == {1: EVERYTHING}


def test_stop_serving(client: TestClient, data_dir: Path, disk: DiskFuseki) -> None:
    """Check that a load that may stop the serving deletes the previous one before storing its triples, not earlier."""
    load(client)
    seen: dict[JobStage, tuple[dict[int, set[str]], int, str]] = {}

    def before(stage: JobStage) -> StageFunction:
        async def look(context: JobContext) -> None:
            page = await asyncio.to_thread(client.get, PAGE)
            seen[stage] = on_disk(data_dir, disk), page.status_code, await asyncio.to_thread(status, client)

        return look

    stand_ins = client.app.state.stand_ins
    client.app.state.stand_ins = {}
    first = {stage: before(stage) for stage in STAGES}

    def then(look: StageFunction, work: StageFunction | None) -> StageFunction:
        async def run(context: JobContext) -> None:
            await look(context)
            if work is not None:
                await work(context)

        return run

    state = load(client, {stage: then(first[stage], stand_ins.get(stage)) for stage in STAGES}, stop_serving="true")
    assert (state.reason, state.ready_generation) == (None, 2)
    for stage in (JobStage.IMPORTS, JobStage.REASONING):
        files, code, text = seen[stage]
        assert (files, code) == ({1: EVERYTHING, 2: {"uploads"}}, 200)
        assert "The site serves load 1 (<code>o.ttl</code>) until this load starts storing its triples." in text
    for stage, own in ((JobStage.LOADING, {"uploads"}), (JobStage.PRE_CACHING, {"uploads", "stores"})):
        files, code, text = seen[stage]
        assert (files, code) == ({2: own}, 503)
        assert "The site serves no ontology until this load is ready." in text
    assert "The site serves" not in status(client)
    assert client.get(PAGE).status_code == 200


def test_stop_serving_applies_once(client: TestClient) -> None:
    """Check that the option to stop serving isn't inherited by the next load, during which the site serves."""
    load(client)
    load(client, stop_serving="true")
    codes: list[int] = []

    async def look(context: JobContext) -> None:
        codes.append((await asyncio.to_thread(client.get, PAGE)).status_code)

    state = load(client, {JobStage.LOADING: look})
    assert (codes, state.stop_serving) == ([200], False)


def test_ready_not_stored(
    client: TestClient, data_dir: Path, disk: DiskFuseki, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Check that a load whose readiness can't be stored fails, never served, and the previous one still is."""
    load(client)
    write = JobStore.write
    served: list[int | None] = []

    def broken(self: JobStore, state: JobState) -> None:
        if state.stage is JobStage.READY:
            served.append(client.app.state.jobs.state.ready_generation)
            raise sqlite3.OperationalError("disk I/O error")
        write(self, state)

    monkeypatch.setattr(JobStore, "write", broken)
    state = load(client)
    assert served == [1]
    assert state.reason is not None and "disk I/O error" in state.reason
    assert JobStore(data_dir / STATE_DB).read() == state
    assert "Title 1" in client.get(PAGE).text
    assert on_disk(data_dir, disk) == {1: EVERYTHING}


@pytest.mark.parametrize("stage", STAGES)
def test_shutdown_during_load(data_dir: Path, disk: DiskFuseki, stage: JobStage) -> None:
    """Check that stopping the app during a load deletes all the load made, and the previous one is served again."""
    with TestClient(loading_app(disk)) as client:
        load(client)
        reached = threading.Event()

        async def hang(context: JobContext) -> None:
            reached.set()
            await asyncio.Event().wait()

        client.app.state.jobs.register(stage, hang)
        client.post(UPLOAD, data={"reasoner": "none"}, files={"ontology": ("o.ttl", TURTLE)})
        assert reached.wait(WAIT_S)
        make_files(data_dir, disk, 2, {"derived"})
    assert on_disk(data_dir, disk) == {1: EVERYTHING}
    with TestClient(loading_app(disk)) as client:
        state = client.app.state.jobs.state
        assert (state.failed_stage, state.reason) == (stage, INTERRUPTED_BY_SHUTDOWN)
        assert "Title 1" in client.get(PAGE).text
        assert on_disk(data_dir, disk) == {1: EVERYTHING}


def test_status_while_loading(client: TestClient) -> None:
    """Check that the status says which load is served while another runs, and nothing of it once that's ready."""
    load(client)
    texts: list[str] = []

    async def look(context: JobContext) -> None:
        texts.append(await asyncio.to_thread(status, client))

    load(client, {JobStage.IMPORTS: look})
    assert "The site serves load 1 (<code>o.ttl</code>) until this load is ready." in texts[0]
    assert "The site serves" not in status(client)


@pytest.mark.parametrize("taken_down", [False, True], ids=["served", "taken down"])
@pytest.mark.parametrize("stage", [JobStage.UPLOADING, *STAGES])
def test_restart_during_load(data_dir: Path, disk: DiskFuseki, stage: JobStage, taken_down: bool) -> None:
    """Check that a restart during a load deletes all it left, and serves the previous one unless it was taken down."""
    with TestClient(loading_app(disk)) as client:
        before = load(client)
    store = JobStore(data_dir / STATE_DB)
    running = JobState(2, stage, STARTED, last_generation=2, served=None if taken_down else before.served)
    store.write(dataclasses.replace(running, stop_serving=taken_down))
    make_files(data_dir, disk, 2)
    (data_dir / "uploads" / OUTBOX_DIR / "partial.ttl").write_text("left")
    with TestClient(loading_app(disk)) as client:
        assert list((data_dir / "uploads" / OUTBOX_DIR).iterdir()) == []
        state = client.app.state.jobs.state
        assert (state.failed_stage, state.reason) == (stage, INTERRUPTED_BY_RESTART)
        assert state == store.read()
        assert client.get(PAGE).status_code == (503 if taken_down else 200)
        assert on_disk(data_dir, disk) == ({} if taken_down else {1: EVERYTHING})


@pytest.mark.parametrize(
    "left",
    [EVERYTHING, {"derived", "usages", "uploads"}, {"usages", "uploads"}, {"uploads"}, {"stores"}],
    ids=lambda left: "+".join(sorted(left)),
)
def test_interrupted_removal(data_dir: Path, disk: DiskFuseki, left: set[str]) -> None:
    """Check that a removal of a replaced load that stopped part-way is completed at the next start."""
    with TestClient(loading_app(disk)) as client:
        load(client)
        state = load(client)
    make_files(data_dir, disk, 1, left)
    with TestClient(loading_app(disk)) as client:
        assert on_disk(data_dir, disk) == {2: EVERYTHING}
        assert client.app.state.jobs.state == state
        assert client.get(PAGE).status_code == 200
        assert_uploads_open(client)
        assert load(client).ready_generation == 3


def test_removal_fails(client: TestClient, data_dir: Path, disk: DiskFuseki, caplog: pytest.LogCaptureFixture) -> None:
    """Check that a store Fuseki can't delete is logged and kept, the rest deleted, and the next load deletes it."""
    load(client)

    async def go_down(context: JobContext) -> None:
        disk.down = True

    assert load(client, {JobStage.PRE_CACHING: go_down}).ready_generation == 2
    assert on_disk(data_dir, disk) == {1: {"stores"}, 2: EVERYTHING}
    assert "Couldn't list Fuseki's datasets, so 1 stores no load needs are kept for now" in caplog.text
    disk.down = False
    stores: list[dict[int, set[str]]] = []

    async def look(context: JobContext) -> None:
        stores.append(on_disk(data_dir, disk))

    load(client, {JobStage.IMPORTS: look})
    assert stores == [{2: EVERYTHING, 3: {"uploads"}}]  # deleted as the load started


def test_removal_kind_fails(
    client: TestClient,
    data_dir: Path,
    disk: DiskFuseki,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Check that failing to delete one kind of file keeps none of the others, and the job stays ready."""
    load(client)

    def fail(*args: object) -> None:
        raise OSError("disk fault")

    monkeypatch.setattr(browl.generations.derived, "remove_others", fail)
    assert load(client).stage is JobStage.READY
    assert on_disk(data_dir, disk) == {1: {"derived"}, 2: EVERYTHING}
    assert "Couldn't delete all the derived databases but generations [2]'s" in caplog.text


HTMX = {"HX-Request": "true", "HX-Current-URL": f"http://testserver{UPLOAD}"}
"""The headers of a poll from the upload page."""


@contextmanager
def held_removal(
    client: TestClient, stages: Mapping[JobStage, StageFunction] = {}, error: Exception | None = None
) -> Iterator[None]:
    """Run a load (`load`), and hold the deletion after its end while the block runs; it then goes on, or fails."""
    jobs = client.app.state.jobs
    remove = jobs._remove_unserved
    entered, release = threading.Event(), threading.Event()

    async def held(state: JobState, retired: bool) -> None:
        if not state.running:
            entered.set()
            await asyncio.to_thread(release.wait, WAIT_S)
            if error is not None:
                raise error
        await remove(state, retired)

    jobs._remove_unserved = held
    loading = threading.Thread(target=lambda: load(client, stages))
    loading.start()
    try:
        assert entered.wait(WAIT_S)
        yield
    finally:
        release.set()
        loading.join(WAIT_S)
        until_sync(lambda: jobs.finishing is None, "the job lock to be released")
        jobs._remove_unserved = remove


def assert_uploads_wait(client: TestClient, work: str) -> None:
    """Check that the pages say what uploads wait for, with the form disabled, and poll without loading anew.

    An upload is refused with the reason.
    """
    generation = client.app.state.jobs.state.generation
    for path in (STATUS, UPLOAD):
        text = client.get(path).text
        assert f'<p class="finishing">{work.capitalize()}…</p>' in text
        assert f'hx-get="{STATUS}" hx-trigger="every 2s"' in text
        assert f'<noscript><meta http-equiv="refresh" content="2; url={path}"></noscript>' in text
    assert '<fieldset class="upload-controls" disabled aria-describedby="upload-wait">' in text
    assert "Load finishing</strong>" in text
    assert f'id="upload-wait">browl is {work}; you can upload once that\'s done.</div>' in text
    poll = client.get(STATUS, headers=HTMX)
    assert "HX-Redirect" not in poll.headers and f'hx-get="{STATUS}" hx-trigger="every 2s"' in poll.text
    reason = f"browl is still {work}; try again shortly"
    response = client.post(UPLOAD, data={"reasoner": "none"}, files={"ontology": ("o.ttl", TURTLE)})
    assert response.status_code == 409 and f"The upload was refused: {reason}</p>" in response.text
    response = client.post(
        UPLOAD,
        data={"reasoner": "none"},
        files={"ontology": ("o.ttl", TURTLE)},
        headers={"Accept": "application/json"},
    )
    assert (response.status_code, response.json()) == (409, {"detail": reason})
    assert client.app.state.jobs.state.generation == generation


def assert_uploads_open(client: TestClient) -> None:
    """Check that the pages neither poll nor say that uploads wait, and a poll from when they did loads the page."""
    for path in (STATUS, UPLOAD):
        text = client.get(path).text
        assert "finishing" not in text and 'hx-trigger="every' not in text and 'http-equiv="refresh"' not in text
    assert '<fieldset class="upload-controls">' in text and "Load finishing" not in text
    assert client.get(STATUS, headers=HTMX).headers["HX-Redirect"] == UPLOAD


@pytest.mark.parametrize("error", [None, OSError("disk fault")], ids=["removed", "removal fails"])
def test_uploads_wait_for_removal(client: TestClient, error: Exception | None) -> None:
    """Check that while a replaced load is deleted, the new one is served, and the admin pages say uploads must wait.

    Once that's over, even if it failed, an upload can start.
    """
    load(client)
    with held_removal(client, error=error):
        assert "Title 2" in client.get(PAGE).text
        assert '<span class="pill pill-ready">Ready</span>' in status(client)
        now = client.get(STATUS, headers={"Accept": "application/json"}).json()
        assert (now["stage"], now["running"], now["served_generation"]) == ("ready", False, 2)
        assert_uploads_wait(client, "removing the previous ontology")
    assert_uploads_open(client)
    assert load(client).ready_generation == 3


def test_uploads_wait_after_failure(client: TestClient) -> None:
    """Check that the admin pages say uploads must wait while what a failed load left is deleted."""
    load(client)

    async def fail(context: JobContext) -> None:
        raise StageError("boom")

    with held_removal(client, {JobStage.LOADING: fail}):
        assert '<span class="pill pill-failed">Failed</span>' in status(client)
        assert_uploads_wait(client, "removing what the failed load left")
    assert_uploads_open(client)


def test_uploads_wait_after_first_load(client: TestClient) -> None:
    """Check that the pages don't say a previous ontology is removed when there was none, though uploads must wait."""
    with held_removal(client):
        assert_uploads_wait(client, "finishing the last load")
    assert_uploads_open(client)


def test_uploads_wait_in_other_worker(client: TestClient, data_dir: Path) -> None:
    """Check that an upload is refused with the right reason while another server worker finishes, or runs, a load."""
    state = load(client)
    other = JobLock(data_dir / JOB_LOCK)
    assert other.acquire()
    try:
        response = client.post(UPLOAD, data={"reasoner": "none"}, files={"ontology": ("o.ttl", TURTLE)})
        assert response.status_code == 409
        assert "browl is still finishing the last load; try again shortly" in response.text
        running = JobState(2, JobStage.LOADING, STARTED, last_generation=2, served=state.served)
        JobStore(data_dir / STATE_DB).write(running)
        response = client.post(UPLOAD, data={"reasoner": "none"}, files={"ontology": ("o.ttl", TURTLE)})
        assert response.status_code == 409
        assert "a load job is already running" in response.text
    finally:
        other.release()


def test_new_state_beside_old_volumes(data_dir: Path, disk: DiskFuseki) -> None:
    """Check that an app whose job state has never had a job deletes nothing at startup, only as a load starts."""
    make_files(data_dir, disk, 7)
    with TestClient(loading_app(disk)) as client:
        assert on_disk(data_dir, disk) == {7: EVERYTHING}
        load(client)
        assert on_disk(data_dir, disk) == {1: EVERYTHING}


@pytest.mark.parametrize("stop_serving", [False, True], ids=["replaced", "taken down"])
def test_waits_for_requests(
    app: FastAPI,
    client: TestClient,
    data_dir: Path,
    disk: DiskFuseki,
    monkeypatch: pytest.MonkeyPatch,
    stop_serving: bool,
) -> None:
    """Check that a load isn't deleted until the requests that began while it was served have been answered."""
    load(client)
    reading, release = threading.Event(), threading.Event()
    read_home = browl.lookup.read_home

    async def slow(*args: object) -> object:
        reading.set()
        await asyncio.to_thread(release.wait, WAIT_S)
        assert 1 in on_disk(data_dir, disk)
        return await read_home(*args)  # type: ignore[arg-type]  # passed on as given

    monkeypatch.setattr(browl.lookup, "read_home", slow)
    responses: list[httpx2.Response] = []
    request = threading.Thread(target=lambda: responses.append(client.get(PAGE)))
    request.start()
    assert reading.wait(WAIT_S)
    waited = threading.Event()
    wait = RequestsInProgress.wait

    async def waiting(self: RequestsInProgress, limit_s: float) -> None:
        waited.set()
        await wait(self, limit_s)

    monkeypatch.setattr(RequestsInProgress, "wait", waiting)
    loading = threading.Thread(target=lambda: load(client, stop_serving=str(stop_serving).lower()))
    loading.start()
    assert waited.wait(WAIT_S)
    assert app.state.jobs.state.ready_generation == (None if stop_serving else 2)  # recorded first
    assert on_disk(data_dir, disk)[1] == EVERYTHING
    release.set()
    request.join(WAIT_S)
    loading.join(WAIT_S)
    assert "Title 1" in responses[0].text
    assert app.state.jobs.state.ready_generation == 2
    assert on_disk(data_dir, disk) == {2: EVERYTHING}


def test_waits_for_other_workers(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a load served until now isn't deleted while another worker may read it; and others are at once."""
    assert OTHER_WORKERS_S > STATE_TTL_S
    monkeypatch.setattr(browl.generations, "OTHER_WORKERS_S", 0.125)
    slept: list[float] = []
    sleep = asyncio.sleep

    async def recorded(delay: float) -> None:
        slept.append(delay)
        await sleep(delay)

    monkeypatch.setattr(browl.generations.asyncio, "sleep", recorded)

    async def fail(context: JobContext) -> None:
        raise StageError("boom")

    load(client)
    load(client, {JobStage.PRE_CACHING: fail})
    assert 0.125 not in slept
    load(client)
    assert slept.count(0.125) == 1


def test_drops_connections(client: TestClient) -> None:
    """Check that a load taken down has no connection left open to its derived database, which would keep its space."""
    load(client)
    client.get(PAGE)
    reader = client.app.state.derived
    assert reader._idle
    idle: list[int] = []

    async def look(context: JobContext) -> None:
        idle.append(len(reader._idle))

    load(client, {JobStage.LOADING: look}, stop_serving="true")
    assert idle == [0]


def test_drops_usage_table_connection(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a load taken down has no connection left open to its usage table either."""
    load(client)
    connections: list[sqlite3.Connection] = []

    def connected(*args: object) -> sqlite3.Connection:
        connections.append(sqlite3.connect(":memory:", check_same_thread=False))
        return connections[-1]

    monkeypatch.setattr(browl.usage_tables, "connect", connected)
    tables: UsageTables = client.app.state.usage_tables
    assert client.call(tables.read, 1, lambda connection: 1) == 1
    reader = tables._reader
    assert reader is not None and len(connections) == 1
    load(client, stop_serving="true")
    assert tables._reader is None
    until_sync(lambda: reader._connection is None, "the connection to be closed")
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        connections[0].execute("SELECT 1")


@pytest.mark.parametrize("stop_serving", [False, True], ids=["keep serving", "stop serving"])
def test_usage_table_build(
    disk: DiskFuseki, data_dir: Path, monkeypatch: pytest.MonkeyPatch, stop_serving: bool
) -> None:
    """Check that the served load's usage table goes on building during a load, unless the load is taken down."""

    async def endless(*args: object) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(browl.usage_tables, "fill_usage_table", endless)
    app = make_app(disk.transport, usage_tables=True, settings={"FUSEKI_BASE": str(disk.databases.parent)})
    app.state.stand_ins = {JobStage.PRE_CACHING: derived_stage()}
    with TestClient(app) as client:
        load(client)
        tables: UsageTables = app.state.usage_tables
        until_sync(lambda: table_path(data_dir, 1).with_suffix(".sqlite3.tmp").exists(), "the build to start")
        building: list[bool] = []

        async def fail(context: JobContext) -> None:
            building.append(tables.building(1))
            raise StageError("boom")

        load(client, {JobStage.LOADING: fail}, stop_serving=str(stop_serving).lower())
        assert building == [not stop_serving]
        assert tables.building(1) is not stop_serving
        assert table_path(data_dir, 1).with_suffix(".sqlite3.tmp").exists() is not stop_serving


@pytest.mark.parametrize("failed_since", [False, True], ids=["latest", "later load failed"])
def test_failed_rebuild_keeps_files(
    data_dir: Path, disk: DiskFuseki, monkeypatch: pytest.MonkeyPatch, failed_since: bool
) -> None:
    """Check that a failed rebuild of the served load makes the site "not available", but deletes nothing of it."""
    with TestClient(loading_app(disk)) as client:
        state = load(client)
    if failed_since:
        failed = JobState(2, JobStage.IMPORTS, STARTED, STARTED, JobStage.IMPORTS, "x", last_generation=2)
        JobStore(data_dir / STATE_DB).write(dataclasses.replace(failed, served=state.served))
    monkeypatch.setattr(browl.app.derived, "is_current", lambda *args, **kwargs: False)

    async def rebuild(context: JobContext, http: httpx2.AsyncClient) -> None:
        raise StageError("boom")

    monkeypatch.setattr(browl.app.precache_stage, "rebuild", rebuild)
    settings = {"FUSEKI_BASE": str(disk.databases.parent)}
    with TestClient(make_app(disk.transport, real_stages=True, settings=settings)) as client:
        client.call(client.app.state.jobs.wait)
        assert client.app.state.jobs.state.reason == "rebuilding after a restart: boom"
        response = client.get(PAGE)
        assert response.status_code == 503 and "<h1>Not available</h1>" in response.text
    assert on_disk(data_dir, disk) == {1: EVERYTHING}


def test_status_as_json_during_rebuild(data_dir: Path, disk: DiskFuseki, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that the JSON status has no served load while its derived data is rebuilt, and has it again after."""
    with TestClient(loading_app(disk)) as client:
        load(client)
    monkeypatch.setattr(browl.app.derived, "is_current", lambda *args, **kwargs: False)
    release = threading.Event()

    async def rebuild(context: JobContext, http: httpx2.AsyncClient) -> None:
        await asyncio.to_thread(release.wait, WAIT_S)

    monkeypatch.setattr(browl.app.precache_stage, "rebuild", rebuild)
    settings = {"FUSEKI_BASE": str(disk.databases.parent)}
    with TestClient(make_app(disk.transport, real_stages=True, usage_tables=False, settings=settings)) as client:

        def served() -> tuple[bool, int | None]:
            fields = client.get(STATUS, headers={"Accept": "application/json"}).json()
            return fields["running"], fields["served_generation"]

        assert served() == (True, None)
        release.set()
        client.call(client.app.state.jobs.wait)
        assert served() == (False, 1)


@pytest.mark.anyio
async def test_requests_wait_limit(caplog: pytest.LogCaptureFixture) -> None:
    """Check that only requests in progress when the wait starts are waited for, and only up to the limit."""
    requests = RequestsInProgress()
    first, stuck = requests.begin(), requests.begin()
    waiting = asyncio.create_task(requests.wait(WAIT_S))
    await asyncio.sleep(0)
    requests.begin()  # a later one
    requests.end(first)
    requests.end(stuck)
    await waiting
    requests = RequestsInProgress()
    requests.begin()
    with caplog.at_level(logging.WARNING, logger="browl.requests_in_progress"):
        await requests.wait(0.01)
    assert caplog.messages == ["1 requests are still in progress after 0.01 s, so they may fail"]


@pytest.mark.anyio
async def test_request_ends_as_body_starts() -> None:
    """Check that a request counts until its body's first piece is sent, or it fails, but not while the rest is sent."""
    requests = RequestsInProgress()
    more = asyncio.Event()
    sent: list[str] = []

    async def slow_download(scope: Scope, receive: Receive, send: Send) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        assert len(requests._in_progress) == 1
        await send({"type": "http.response.body", "body": b"a", "more_body": True})
        await more.wait()
        await send({"type": "http.response.body", "body": b"b", "more_body": False})

    async def broken(scope: Scope, receive: Receive, send: Send) -> None:
        assert len(requests._in_progress) == 1
        raise ValueError("boom")

    app = FastAPI()
    app.state.requests = requests
    scope = {"type": "http", "app": app}

    async def send(message: Mapping[str, object]) -> None:
        sent.append(str(message["type"]))

    async def receive() -> dict[str, object]:
        return {}

    download = asyncio.create_task(TrackRequests(slow_download)(scope, receive, send))
    await until(lambda: len(sent) == 2, "the first piece")
    assert not requests._in_progress
    more.set()
    await download
    with pytest.raises(ValueError, match="boom"):
        await TrackRequests(broken)(scope, receive, send)
    assert not requests._in_progress


def test_kept_generations() -> None:
    """Check which generations each job state keeps, so that none served or running is ever deleted."""
    running = JobState(3, JobStage.LOADING, STARTED, served=served_load(1))
    assert running.kept_generations == {1, 3}
    assert running.failed("boom").kept_generations == {1}
    assert running.ready(STARTED).kept_generations == {3}
    assert dataclasses.replace(running, served=None).kept_generations == {3}
    assert running.rebuilding(STARTED).kept_generations == {1}
    assert running.rebuilding(STARTED).failed("boom").kept_generations == {1}
