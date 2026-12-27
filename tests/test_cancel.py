"""Tests for the admin's cancel (A-10): its route and form, and what it stops and removes in each stage of a load.

The runner's own part is tested in `tests/test_jobs.py`, and the usage table's build in `tests/test_usage_tables.py`.
"""

import asyncio
import functools
import http.client
import logging
import re
import shutil
import stat
import sys
import urllib.parse
from collections.abc import Callable, Iterator
from pathlib import Path

import httpx2
import pytest
from fastapi import FastAPI

import browl.imports
from browl import derived
from browl.auth import SESSION_COOKIE
from browl.derived import Meta
from browl.enums import JobStage, Reasoner, SiteState
from browl.jobs import REBUILDING, STATE_DB, JobContext, JobState, JobStore
from browl.precache.keys import build_keys
from browl.precache.stage import HOOKS
from tests.helpers import (
    AUTH_ON,
    LOADED_AT,
    SEED_ADMIN,
    TSV,
    WAIT_S,
    OwnServer,
    TestClient,
    answer,
    empty_fuseki,
    endless,
    left_in_group,
    make_app,
    make_settings,
    sent_query,
    served_load,
    session_cookie,
    sign_in_as,
    turtle,
    until,
    until_sync,
)

ADMIN = "/_browl/admin"
CANCEL, STATUS, UPLOAD = f"{ADMIN}/cancel", f"{ADMIN}/status", f"{ADMIN}/upload"
HTMX = {"HX-Request": "true"}
BY_ADMIN = f"cancelled by {SEED_ADMIN}"
IRI = "http://example.org/o"
UPLOADS = {
    ".ttl": turtle(IRI).encode(),
    ".ofn": f"Ontology(<{IRI}>)".encode(),
}


def offered(client: TestClient, page: str = STATUS) -> tuple[dict[str, str], str]:
    """Return the fields of a page's one Cancel form, and what it asks."""
    text = client.get(page).text
    [form] = re.findall(rf'<form class="cancel" method="post" action="{CANCEL}".*?</form>', text, re.DOTALL)
    question = re.search(r'data-confirm="([^"]*)"', form)
    assert question is not None
    return dict(re.findall(r'name="(\w+)" value="([^"]*)"', form)), question[1]


def cancel(client: TestClient, fields: dict[str, str], **headers: str) -> httpx2.Response:
    """Post a Cancel form's fields, without following a redirect."""
    return client.post(CANCEL, data=fields, headers=headers, follow_redirects=False)


def wait_over(client: TestClient, app: FastAPI) -> JobState:
    """Wait until the job is over with, what it left removed, and return the state, which the database has too."""
    jobs = app.state.jobs
    client.call(until, lambda: jobs._work is None, "the job to be over with")
    state: JobState = jobs.state
    assert JobStore(app.state.settings.data_dir / STATE_DB).read() == state
    return state


# What's stopped and removed in each stage, with stand-ins for the tools that say they run, and don't end


class Deployment:
    """An app that serves load 1 and runs its own stages, with stand-ins for the tools and Fuseki.

    Attributes:
        pid: Where a tool that hangs writes its process group.
        hanging: Set once a request to Fuseki, or for an import, hangs.
        closed: Set once such an import's connection is closed.
        building: The store whose hooks' queries hang.
    """

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Lay out load 1's files, and the tools, each of which succeeds at once."""
        self.data_dir = make_settings().data_dir
        self.pid = tmp_path / "pid"
        self.hanging, self.closed = asyncio.Event(), asyncio.Event()
        self.building = "gen-2"
        self.fuseki_base = tmp_path / "fuseki"
        self.jena_home = tmp_path / "jena"
        java_home = tmp_path / "java"
        monkeypatch.setenv("JAVA_HOME", str(java_home))
        self.tools = {"java": java_home / "bin" / "java"}
        self.tools |= {name: self.jena_home / "bin" / name for name in ("riot", "tdb2.tdbloader", "tdb2.tdbquery")}
        for path in self.tools.values():  # not scripts, whose first run macOS can hold up for seconds
            path.parent.mkdir(parents=True, exist_ok=True)
            path.symlink_to(shutil.which("true") or "")
        self.settings = {
            **AUTH_ON,
            "FUSEKI_BASE": str(self.fuseki_base),
            "JENA_HOME": str(self.jena_home),
            "SANDBOX_SOCKET": "",
        }
        settings = make_settings(self.settings)
        ready = JobState(1, JobStage.READY, LOADED_AT, LOADED_AT, served=served_load())
        JobStore(self.data_dir / STATE_DB).write(ready)
        for path in (self.data_dir / "uploads" / "1" / "ontology.ttl", self.fuseki_base / "databases" / "gen-1" / "x"):
            path.parent.mkdir(parents=True)
            path.write_text("")
        with derived.build(self.data_dir, Meta(1, Reasoner.NONE, LOADED_AT), build_keys(settings, HOOKS)):
            pass
        self.app = make_app(httpx2.MockTransport(self.fuseki), real_stages=True, settings=self.settings)

    def tool(self, name: str, script: str) -> None:
        """Make a tool a shell script."""
        path = self.tools[name]
        path.unlink()
        path.write_text(f"#!/bin/sh\n{script}\n")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)

    def hang(self, name: str, output: Path) -> None:
        """Make a tool write some output, start a process of its own, and not end."""
        started = f"echo $$ > {self.pid}.tmp; mv {self.pid}.tmp {self.pid}"
        self.tool(name, f"mkdir -p {output.parent}; echo partial > {output}; sleep 600 & {started}; wait")

    async def fuseki(self, request: httpx2.Request) -> httpx2.Response:
        """Answer as a Fuseki that serves load 1's store; a hook's query, after the header's, hangs."""
        if request.url.path == "/$/datasets":
            return httpx2.Response(200, json={"datasets": [{"ds.name": "/gen-1"}]})
        if request.url.path == f"/{self.building}/sparql":
            query, _ = sent_query(request)
            if "VALUES" not in query and "owl:Ontology" not in query:
                self.hanging.set()
                await asyncio.Event().wait()
            return httpx2.Response(200, headers={"Content-Type": TSV}, content=answer(query))
        return empty_fuseki(request)

    def files(self) -> list[str]:
        """Return the loads' files and directories, and the tools' outputs."""
        directories = (self.data_dir / "uploads", self.fuseki_base / "databases", self.data_dir / "derived")
        outputs = self.data_dir / "uploads" / "outbox"
        paths = [path for directory in directories for path in directory.iterdir() if path != outputs]
        return sorted(path.name for path in [*paths, *(outputs.iterdir() if outputs.is_dir() else ())])


@pytest.fixture
def deployment(data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Deployment:
    """Return a deployment that serves load 1."""
    return Deployment(tmp_path, monkeypatch)


SERVED_FILES = ["1", "1.sqlite3", "gen-1"]
"""`Deployment.files` when only load 1's are there."""


def cancel_load(client: TestClient, deployment: Deployment, stage: JobStage) -> None:
    """Cancel the running load by its form, and check that load 1 is served as before, and nothing else is left."""
    assert len(deployment.files()) > len(SERVED_FILES)
    fields, question = offered(client)
    assert question == "Cancel this load? The site keeps serving the current ontology."
    response = cancel(client, fields)
    assert (response.status_code, response.headers["Location"]) == (303, STATUS)
    state = wait_over(client, deployment.app)
    assert (state.generation, state.failed_stage, state.reason) == (2, stage, BY_ADMIN)
    assert (state.ready_generation, state.site) == (1, SiteState.AVAILABLE)
    assert deployment.files() == SERVED_FILES


@pytest.mark.parametrize(
    ("tool", "suffix", "reasoner", "stage"),
    [
        ("riot", ".ttl", "none", JobStage.IMPORTS),
        ("java", ".ofn", "none", JobStage.IMPORTS),
        ("java", ".ttl", "elk", JobStage.REASONING),
        ("tdb2.tdbloader", ".ttl", "none", JobStage.LOADING),
        ("tdb2.tdbquery", ".ttl", "none", JobStage.LOADING),
    ],
    ids=["listing imports", "converting OFN", "reasoning", "storing", "counting"],
)
def test_cancel_stops_tool(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch, tool: str, suffix: str, reasoner: str, stage: JobStage
) -> None:
    """Check that cancelling a load stops the tool that runs, with what it started, and deletes all it made."""
    if suffix == ".ofn":
        monkeypatch.setattr(sys, "executable", str(deployment.tools["java"]))  # which starts the lister's JVM
    outbox, store = deployment.data_dir / "uploads" / "outbox", deployment.fuseki_base / "databases" / "gen-2"
    deployment.hang(tool, (outbox if tool in ("java", "riot") else store) / "partial")
    with TestClient(deployment.app) as client:
        sign_in_as(client, deployment.data_dir, SEED_ADMIN)
        upload = {"ontology": (f"o{suffix}", UPLOADS[suffix])}
        assert client.post(UPLOAD, data={"reasoner": reasoner}, files=upload).status_code == 200
        until_sync(deployment.pid.exists, f"{tool} to run")
        cancel_load(client, deployment, stage)
        assert client.call(left_in_group, int(deployment.pid.read_text())) == []


def test_cancel_stops_fetch(deployment: Deployment, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that cancelling a load closes the connection an import is being fetched on."""

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")
        deployment.hanging.set()
        await reader.read()  # until the client closes
        writer.close()
        deployment.closed.set()

    monkeypatch.setattr(browl.imports, "is_public", lambda address: True)
    with TestClient(deployment.app) as client:
        server = client.call(asyncio.start_server, serve, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        listed = f"<{IRI}> <http://www.w3.org/2002/07/owl#imports> <http://127.0.0.1:{port}/i.ttl> ."
        deployment.tool("riot", f"echo '{listed}'")
        sign_in_as(client, deployment.data_dir, SEED_ADMIN)
        client.post(UPLOAD, data={"reasoner": "none"}, files={"ontology": ("o.ttl", UPLOADS[".ttl"])})
        client.call(asyncio.wait_for, deployment.hanging.wait(), WAIT_S)
        cancel_load(client, deployment, JobStage.IMPORTS)
        client.call(asyncio.wait_for, deployment.closed.wait(), WAIT_S)
        client.call(server.close)


def test_cancel_pre_caching(deployment: Deployment) -> None:
    """Check that cancelling a load as pre-caching waits for a query deletes the database it was building."""

    async def loaded(context: JobContext) -> None:
        (deployment.fuseki_base / "databases" / "gen-2").mkdir()

    with TestClient(deployment.app) as client:
        deployment.app.state.jobs.register(JobStage.LOADING, loaded)
        sign_in_as(client, deployment.data_dir, SEED_ADMIN)
        client.post(UPLOAD, data={"reasoner": "none"}, files={"ontology": ("o.ttl", UPLOADS[".ttl"])})
        client.call(asyncio.wait_for, deployment.hanging.wait(), WAIT_S)
        assert "2.sqlite3.tmp" in deployment.files()
        cancel_load(client, deployment, JobStage.PRE_CACHING)


def test_cancel_stops_rebuild(deployment: Deployment) -> None:
    """Check that cancelling a rebuild deletes the database it was building, and keeps the store and the old one."""
    with derived.build(deployment.data_dir, Meta(1, Reasoner.NONE, LOADED_AT), {}):  # not current
        pass
    deployment.building = "gen-1"
    with TestClient(deployment.app) as client:
        client.call(asyncio.wait_for, deployment.hanging.wait(), WAIT_S)
        sign_in_as(client, deployment.data_dir, SEED_ADMIN)
        assert "1.sqlite3.tmp" in deployment.files()
        assert cancel(client, offered(client)[0]).status_code == 303
        state = wait_over(client, deployment.app)
        assert (state.reason, state.site) == (f"{REBUILDING}: {BY_ADMIN}", SiteState.NOT_AVAILABLE)
        assert deployment.files() == SERVED_FILES


def cancels_logged(caplog: pytest.LogCaptureFixture) -> list[str]:
    """Return the log's lines that name the admin who cancels."""
    return [message for message in caplog.messages if SEED_ADMIN in message]


def start_sending(address: urllib.parse.SplitResult, headers: dict[str, str]) -> http.client.HTTPConnection:
    """Send the first part of a large upload; return the connection."""
    start = (
        b'--b\r\nContent-Disposition: form-data; name="reasoner"\r\n\r\nnone\r\n'
        b'--b\r\nContent-Disposition: form-data; name="ontology"; filename="o.ttl"\r\n\r\n'
    )
    sender = http.client.HTTPConnection(address.hostname or "", address.port, timeout=WAIT_S)
    multipart = {"Content-Type": "multipart/form-data; boundary=b", "Content-Length": "50000000"}
    sender.putrequest("POST", UPLOAD)
    for name, value in {**headers, **multipart}.items():
        sender.putheader(name, value)
    sender.endheaders()
    sender.send(start + UPLOADS[".ttl"] + b"#" * 20_000)
    return sender


@pytest.mark.parametrize("json", [False, True])
def test_cancel_upload(
    live_server: Callable[[FastAPI], OwnServer], deployment: Deployment, caplog: pytest.LogCaptureFixture, json: bool
) -> None:
    """Check that cancelling a load as its file arrives refuses the upload, saying why, and deletes the partial file.

    The sender gets the response though it has sent only part of the file. The log says once who cancelled it, and that
    it stopped, with no traceback.
    """
    caplog.set_level(logging.INFO)
    server = live_server(deployment.app)
    address = urllib.parse.urlsplit(server.url)
    cookie = {"Cookie": f"{SESSION_COOKIE}={session_cookie(server.data_dir, SEED_ADMIN)}"}
    accept = {"Accept": "application/json"} if json else {}
    sender = start_sending(address, cookie | accept)
    jobs = server.app.state.jobs
    until_sync(lambda: "2" in deployment.files(), "the upload's file")
    with httpx2.Client(base_url=server.url, headers=cookie) as other:
        fields = {"kind": "load", "generation": "2", "stays_available": "true"}
        assert other.post(CANCEL, data=fields).status_code == 303
        response = sender.getresponse()
        body = response.read().decode()
    sender.close()
    assert response.status == 409
    if json:
        assert body == f'{{"detail":"{BY_ADMIN}"}}'
    else:
        assert f'role="alert">The upload was refused: {BY_ADMIN}</p>' in body
    until_sync(lambda: jobs._work is None, "the job to be over with")
    assert (jobs.state.failed_stage, jobs.state.reason) == (JobStage.UPLOADING, BY_ADMIN)
    assert deployment.files() == SERVED_FILES
    assert cancels_logged(caplog) == [f"Load cancelled: generation 2, by {SEED_ADMIN}"]
    assert caplog.messages.count("Load job 2 stopped in stage uploading: cancelled") == 1
    assert [record for record in caplog.records if record.exc_info] == []


def test_cancel_upload_then_disconnect(live_server: Callable[[FastAPI], OwnServer], deployment: Deployment) -> None:
    """Check that a sender who cancels and disconnects at once, as the upload page does, is recorded as cancelling."""
    server = live_server(deployment.app)
    address = urllib.parse.urlsplit(server.url)
    cookie = {"Cookie": f"{SESSION_COOKIE}={session_cookie(server.data_dir, SEED_ADMIN)}"}
    sender = start_sending(address, cookie)
    until_sync(lambda: "2" in deployment.files(), "the upload's file")
    with httpx2.Client(base_url=server.url, headers=cookie | HTMX) as other:
        fields = {"kind": "load", "generation": "2", "stays_available": "true"}
        answer = other.post(f"{CANCEL}?uploading", data=fields).text
        sender.close()
    assert "Cancelling…" in answer and f'hx-get="{STATUS}?uploading"' in answer
    jobs = server.app.state.jobs
    until_sync(lambda: jobs._work is None, "the job to be over with")
    assert (jobs.state.failed_stage, jobs.state.reason) == (JobStage.UPLOADING, BY_ADMIN)
    assert deployment.files() == SERVED_FILES


# The form, its question and the route, with stages that only wait


@pytest.fixture
def app(data_dir: Path) -> FastAPI:
    """Return an app with sign-in on, and no stages."""
    return make_app(settings=AUTH_ON)


@pytest.fixture
def client(app: FastAPI, data_dir: Path) -> Iterator[TestClient]:
    """Yield a client signed in as the seed admin."""
    with TestClient(app) as test_client:
        sign_in_as(test_client, data_dir, SEED_ADMIN)
        yield test_client


def start_job(client: TestClient, app: FastAPI, stage: JobStage, stop_serving: bool = False) -> None:
    """Start a load, and return once it's in a stage, where it stays."""
    entered = asyncio.Event()

    app.state.jobs.register(stage, endless(entered))
    client.call(functools.partial(app.state.jobs.start, stop_serving=stop_serving))
    client.call(asyncio.wait_for, entered.wait(), WAIT_S)


def run_job(client: TestClient, app: FastAPI) -> None:
    """Run a load to its end."""
    client.call(app.state.jobs.start)
    client.call(app.state.jobs.wait)


KEEPS = "The site keeps serving the current ontology."
NO_OTHER = "The site has no other ontology, so it will be “not available” until a new upload is loaded."


@pytest.mark.parametrize(
    ("served", "stage", "stop_serving", "outcome"),
    [
        (True, JobStage.LOADING, False, KEEPS),
        (True, JobStage.REASONING, True, KEEPS),
        (True, JobStage.LOADING, True, NO_OTHER),
        (True, JobStage.PRE_CACHING, True, NO_OTHER),
        (False, JobStage.IMPORTS, False, NO_OTHER),
    ],
    ids=["reload", "before it's taken down", "taken down", "taken down, pre-caching", "first load"],
)
@pytest.mark.parametrize("page", [STATUS, UPLOAD])
def test_question_is_right(
    client: TestClient, app: FastAPI, page: str, served: bool, stage: JobStage, stop_serving: bool, outcome: str
) -> None:
    """Check that both pages ask before a load is cancelled, and that what they say then happens to the site."""
    if served:
        run_job(client, app)
    start_job(client, app, stage, stop_serving)
    fields, question = offered(client, page)
    assert question == f"Cancel this load? {outcome}"
    cancel(client, fields)
    state = wait_over(client, app)
    assert state.site is (SiteState.AVAILABLE if outcome == KEEPS else SiteState.NOT_AVAILABLE)
    text = client.get(page).text
    assert '<span class="pill pill-cancelled">Cancelled</span>' in text
    assert "step step-cancelled" in text and "step-failed" not in text
    assert f"Cancelled</strong>: {BY_ADMIN}</p>" in text
    assert "cancelled after" in " ".join(text.split())
    assert 'class="cancel"' not in text


def test_admin_named_only_to_admins(client: TestClient, app: FastAPI) -> None:
    """Check that the public pages, once a load is cancelled, don't name the admin, or say it was cancelled."""
    start_job(client, app, JobStage.LOADING)
    cancel(client, offered(client)[0])
    wait_over(client, app)
    assert SEED_ADMIN in client.get(STATUS).text
    client.cookies.clear()
    for path in ("/example.org/o", "/_browl/load-progress", "/_browl/api/v1/info"):
        text = client.get(path).text
        assert SEED_ADMIN not in text and "ancelled" not in text


def test_cancelling_shown(client: TestClient, app: FastAPI) -> None:
    """Check that a load that hasn't stopped yet says it's being cancelled, with no Cancel; a second cancel is no error.

    An htmx request gets the status fragment, and takes any earlier refusal away.
    """
    entered, stop = asyncio.Event(), asyncio.Event()

    async def slow_to_stop(context: JobContext) -> None:
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            await stop.wait()

    app.state.jobs.register(JobStage.LOADING, slow_to_stop)
    client.call(app.state.jobs.start)
    client.call(asyncio.wait_for, entered.wait(), WAIT_S)
    fields, _ = offered(client)
    for _ in range(2):
        response = cancel(client, fields, **HTMX)
        assert response.status_code == 200
        assert response.text.count('<section id="job-status"') == 1
        assert "<p>Cancelling…</p>" in response.text
        assert 'class="cancel"' not in response.text
        assert '<p id="cancel-refused" class="failure" role="alert" hidden hx-swap-oob="true"></p>' in response.text
    client.call(stop.set)
    assert wait_over(client, app).reason == BY_ADMIN


def test_outdated_form_refused(client: TestClient, app: FastAPI) -> None:
    """Check that a form whose load has ended, or whose ontology was taken down since, cancels nothing and says why."""
    run_job(client, app)
    reasoned = asyncio.Event()

    async def reasoning(context: JobContext) -> None:
        await reasoned.wait()

    app.state.jobs.register(JobStage.REASONING, reasoning)
    client.call(functools.partial(app.state.jobs.start, stop_serving=True))
    client.call(until, lambda: app.state.jobs.state.stage is JobStage.REASONING, "reasoning")
    fields, _ = offered(client)
    entered = asyncio.Event()
    app.state.jobs.register(JobStage.LOADING, endless(entered))
    client.call(reasoned.set)
    client.call(asyncio.wait_for, entered.wait(), WAIT_S)
    refusals = [cancel(client, fields), cancel(client, fields, **HTMX), cancel(client, {**fields, "generation": "1"})]
    assert [response.status_code for response in refusals] == [409, 200, 409]
    for response in refusals[:2]:
        assert "The load wasn&#39;t cancelled: the current ontology has been taken down" in response.text
        assert " hidden" not in response.text.split('id="cancel-refused"')[1].split(">")[0]
    assert "<title>Load status" in refusals[0].text and "<title>" not in refusals[1].text
    assert "The load had already ended, so nothing was cancelled." in refusals[2].text
    assert app.state.jobs.state.running
    assert cancel(client, offered(client)[0]).status_code == 303
    assert wait_over(client, app).reason == BY_ADMIN


def test_no_cancel_while_finishing(client: TestClient, app: FastAPI) -> None:
    """Check that no cancel is offered once a load has ended, while what it no longer needs is deleted."""
    removed = asyncio.Event()

    async def remove(state: JobState, retired: bool) -> None:
        if not state.running:
            await asyncio.wait_for(removed.wait(), WAIT_S)  # so a failure here can't hold up the shutdown

    app.state.jobs._remove_unserved = remove
    client.call(app.state.jobs.start)
    client.call(until, lambda: app.state.jobs.finishing is not None, "the load to end")
    assert 'class="cancel"' not in client.get(STATUS).text
    client.call(removed.set)
    wait_over(client, app)
    start_job(client, app, JobStage.LOADING)
    removed.clear()
    cancel(client, offered(client)[0])
    client.call(until, lambda: app.state.jobs.finishing is not None, "the load to be cancelled")
    text = client.get(STATUS).text
    assert 'class="cancel"' not in text
    assert "Removing what the cancelled load left…" in text
    client.call(removed.set)
    wait_over(client, app)


def test_cancel_rebuild(data_dir: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Check the question for a rebuild, and that it's cancelled, which a form for a load of its number can't do.

    A load started then asks the same, and a restart, once that's cancelled too, does try the rebuild again.
    """
    caplog.set_level(logging.INFO)
    outcome = (
        "The site will be “not available” until a restart of browl tries the rebuild again, or a new upload is loaded."
    )
    ready = JobState(1, JobStage.READY, LOADED_AT, LOADED_AT, served=served_load())
    JobStore(data_dir / STATE_DB).write(ready)
    app = make_app(real_stages=True, settings=AUTH_ON)
    entered, restarted = asyncio.Event(), asyncio.Event()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("browl.precache.stage.rebuild", endless(entered))
        with TestClient(app) as client:
            sign_in_as(client, data_dir, SEED_ADMIN)
            client.call(asyncio.wait_for, entered.wait(), WAIT_S)
            fields, question = offered(client)
            assert question == f"Cancel this rebuild? {outcome}"
            assert cancel(client, {**fields, "kind": "load"}).status_code == 409
            assert cancel(client, fields).status_code == 303
            state = wait_over(client, app)
            assert (state.reason, state.site) == (f"{REBUILDING}: {BY_ADMIN}", SiteState.NOT_AVAILABLE)
            assert state.ready_generation == 1
            assert cancels_logged(caplog) == [f"Rebuild cancelled: generation 1, by {SEED_ADMIN}"]
            start_job(client, app, JobStage.IMPORTS)
            fields, question = offered(client)
            assert question == f"Cancel this load? {outcome}"
            cancel(client, fields)
            assert wait_over(client, app).site is SiteState.NOT_AVAILABLE
        patch.setattr("browl.precache.stage.rebuild", endless(restarted))
        with TestClient(make_app(real_stages=True, settings=AUTH_ON)) as client:
            client.call(asyncio.wait_for, restarted.wait(), WAIT_S)


def test_cancel_usage_table(
    client: TestClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Check that the usage table's build is cancelled by its form, and shown as cancelled, not failed (A-10)."""
    caplog.set_level(logging.INFO)
    run_job(client, app)
    tables = app.state.usage_tables

    monkeypatch.setattr(tables, "_run", endless())
    client.call(tables.start, 1, ())
    fields, question = offered(client)
    assert question == (
        "Cancel building the usage table? The site keeps serving the ontology, but some usage lists and counts will be"
        " missing until browl restarts or a new ontology is loaded."
    )
    response = cancel(client, fields, **HTMX)
    assert "The usage table's build was cancelled, so some usage lists and counts are missing" in response.text
    assert "build failed" not in response.text
    assert "hx-get" not in response.text  # nothing to poll for
    assert tables.state(1) == "failed"  # to the public pages
    assert app.state.jobs.state.site is SiteState.AVAILABLE
    assert cancel(client, fields).status_code == 303  # as a second admin's
    assert cancels_logged(caplog) == [f"Usage-table cancelled: generation 1, by {SEED_ADMIN}"]
    refused = cancel(client, {**fields, "generation": "7"})
    assert refused.status_code == 409
    assert "The build had already ended, so nothing was cancelled." in refused.text


def test_cancel_needs_admin(client: TestClient, app: FastAPI) -> None:
    """Check that only an admin, on browl's own pages, can cancel; and that the form's body is limited."""
    start_job(client, app, JobStage.LOADING)
    fields, _ = offered(client)
    assert cancel(client, fields, **{"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert cancel(client, {**fields, "kind": "x" * 5000}).status_code == 413
    client.cookies.clear()
    assert cancel(client, fields).status_code == 401
    assert app.state.jobs.state.running and not app.state.jobs.cancelling


def test_cancel_without_authentication(data_dir: Path) -> None:
    """Check that when sign-in is off, no one is named, not even by the cookie of an old session."""
    app = make_app()
    with TestClient(app) as client:
        client.cookies.set(SESSION_COOKIE, session_cookie(data_dir, SEED_ADMIN))
        start_job(client, app, JobStage.LOADING)
        cancel(client, offered(client)[0])
        assert wait_over(client, app).reason == "cancelled by an admin"
