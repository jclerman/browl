"""Tests for how the admin status shows a load job's stages."""

import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from browl.admin import status_context
from browl.enums import JobStage, Reasoner, Work
from browl.job_view import Activity, StepState, job_elapsed, job_steps, running_activity, usage_table_activity
from browl.jobs import JobState
from browl.pages import templates
from browl.precache.usage_table import Progress
from tests.helpers import served_load
from tests.test_pages import FakeTables

NOW = datetime.now(UTC)


def test_reasoner_named() -> None:
    """Check that a job with a reasoner shows the reasoning stage as inferring axioms, with the reasoner's name."""
    step = job_steps(JobState(1, JobStage.REASONING, NOW, reasoner=Reasoner.HERMIT))[2]
    assert (step.state, step.label, step.note) == (StepState.CURRENT, "Inferring Axioms", "HermiT")


def test_no_reasoner_failed() -> None:
    """Check that a job with no reasoner that failed in reasoning shows that stage as failed, not skipped."""
    job = JobState(1, JobStage.REASONING, NOW, NOW, JobStage.REASONING, "boom", reasoner=Reasoner.NONE)
    step = job_steps(job)[2]
    assert (step.state, step.label, step.note) == (StepState.FAILED, "Inference Failed", None)


def test_rebuild_running() -> None:
    """Check that a rebuild, running in pre-caching under its ready generation, shows that stage as current."""
    steps = job_steps(
        JobState(1, JobStage.PRE_CACHING, NOW, served=served_load(1, usable=False), reasoner=Reasoner.ELK)
    )
    assert [step.state for step in steps] == [StepState.DONE] * 4 + [StepState.CURRENT, StepState.PENDING]


def test_not_started() -> None:
    """Check that a job that hasn't started has no stages to show."""
    with pytest.raises(ValueError, match="hasn't started"):
        job_steps(JobState())


def test_step_times() -> None:
    """Check that done and failed boxes show how long their stage took, the current one its time so far, others none."""
    seconds = {JobStage.UPLOADING: 3.0, JobStage.IMPORTS: 72.0, JobStage.REASONING: 0.1}
    running = JobState(1, JobStage.LOADING, NOW, stage_started_at=NOW - timedelta(seconds=5), stage_seconds=seconds)
    assert [step.time for step in job_steps(running, NOW)] == ["3 s", "1 min 12 s", None, "5 s", None, None]
    failed = JobState(
        1, JobStage.REASONING, NOW, NOW, JobStage.REASONING, "boom", reasoner=Reasoner.ELK, stage_seconds=seconds
    )
    assert [step.time for step in job_steps(failed, NOW)][:4] == ["3 s", "1 min 12 s", "0 s", None]


def test_step_time_unknown() -> None:
    """Check that a state stored before stage times were recorded shows none."""
    assert {step.time for step in job_steps(JobState(1, JobStage.LOADING, NOW), NOW)} == {None}


def test_running_activity() -> None:
    """Check that the running stage's activity has its label, time so far, detail and percentage, clamped to 0-100."""
    state = JobState(
        1, JobStage.LOADING, NOW, stage_started_at=NOW - timedelta(seconds=4), detail="Added 5 triples", fraction=1.5
    )
    assert running_activity(state, job_steps(state, NOW)) == Activity(
        "Storing Triples", "4 s", "Added 5 triples", 100.0
    )
    ended = JobState(1, JobStage.READY, NOW, NOW, served=served_load())
    assert running_activity(ended, job_steps(ended, NOW)) is None


@pytest.mark.parametrize(
    ("progress", "detail", "percent"),
    [
        (Progress(started=0.0), "Step 1 of 3: Counting triples", None),
        (Progress(started=0.0, triples=0), "Step 1 of 3: Counting triples", None),
        (Progress(started=0.0, triples=3, scanned=1), "Step 2 of 3: Scanned 1 of 3 triples (33%)", 33.3),
        (Progress(started=0.0, triples=3, scanned=3, scanned_at=5.0), "Step 3 of 3: Writing the table", None),
    ],
)
def test_usage_table_activity(progress: Progress, detail: str, percent: float | None) -> None:
    """Check the usage table build's activity in each of its phases."""
    assert usage_table_activity(progress, now=3.0) == Activity("Building the usage table", "3 s", detail, percent)


def test_detail_parts_kept_whole() -> None:
    """Check that the panel's detail line puts each " · " part in a span of its own, so it wraps between parts."""
    state = JobState(1, JobStage.PRE_CACHING, NOW, stage_started_at=NOW, detail="Hook 2 of 7, names · 28 s · indexing")
    url_for = lambda name: SimpleNamespace(path="/status")  # noqa: E731
    page = templates.get_template("admin/_job_status.html").render(**status_context(state), url_for=url_for)
    expected = '<p class="step-detail"><span>Hook 2 of 7, names</span> · <span>28 s</span> · <span>indexing</span></p>'
    assert expected in page


def test_rebuild_times() -> None:
    """Check that a rebuild after a restart counts neither the time the job sat ready nor the stage it redoes twice."""
    done = NOW - timedelta(minutes=30)
    seconds = {JobStage.UPLOADING: 8.0, JobStage.IMPORTS: 27.0, JobStage.LOADING: 78.0, JobStage.PRE_CACHING: 450.0}
    ready = JobState(1, JobStage.READY, done - timedelta(seconds=563), done, stage_seconds=seconds)
    ready = replace(ready, stage_started_at=done)
    rebuilding = replace(ready.entering(JobStage.PRE_CACHING, NOW), finished_at=None)
    assert JobStage.READY not in rebuilding.stage_seconds  # not the 30 min it sat ready
    later = NOW + timedelta(seconds=60)
    assert job_elapsed(rebuilding, later) == "2 min 53 s"  # 8 + 27 + 78, then 60 s of the rebuild
    rebuilt = replace(rebuilding.entering(JobStage.READY, later), finished_at=later)
    assert job_elapsed(rebuilt, later) == "2 min 53 s"


def status_page(state: JobState, tables: FakeTables | None = None, **options: Any) -> str:
    """Return the status fragment of a job state, with whitespace collapsed."""
    context = status_context(state, tables, **options)  # type: ignore[arg-type]  # a stand-in
    url_for = lambda name: SimpleNamespace(path=f"/{name}")  # noqa: E731
    return " ".join(templates.get_template("admin/_job_status.html").render(**context, url_for=url_for).split())


def test_no_usage_table_cancel_while_finishing() -> None:
    """Check that the usage table's build has no Cancel while its load still holds up uploads, as its state changes."""
    tables = FakeTables(Progress(triples=200, scanned=50))
    assert 'id="cancel-usage-table"' in status_page(SERVED.job, tables)
    page = status_page(SERVED.job, tables, finishing=Work.REMOVING_PREVIOUS)
    assert "Building the usage table" in page and "cancel-usage-table" not in page


@pytest.mark.parametrize(("reason", "ended"), [("cancelled by an admin", "it was cancelled"), ("boom", "the failure")])
def test_upload_ended(reason: str, ended: str) -> None:
    """Check how much of the file the status says was received, and that it gives the upload page the reason (P-36).

    It does that only once another upload can start, which the page then offers.
    """
    state = JobState(1, JobStage.UPLOADING, NOW, NOW, JobStage.UPLOADING, reason, upload_name="o.ttl", upload_bytes=9)
    state = replace(state, upload_syntax="Turtle")
    assert f"received before {ended}." in status_page(state)
    assert f'data-refused="{reason}"' in status_page(state, while_uploading=True)
    assert "data-refused" not in status_page(state, finishing=Work.REMOVING_CANCELLED, while_uploading=True)


STARTED = datetime(2026, 1, 1, tzinfo=UTC)
SERVED = replace(
    served_load(1),
    ready_at=STARTED + timedelta(days=1),  # rebuilt since
    reasoner=Reasoner.ELK,
    upload_name="served.ttl",
    upload_syntax="Turtle",
    triples=1234,
    stage_seconds={
        JobStage.UPLOADING: 3.0,
        JobStage.IMPORTS: 72.0,
        JobStage.REASONING: 8.0,
        JobStage.LOADING: 27.0,
        JobStage.PRE_CACHING: 60.0,
    },
)
"""A load that's served, which took 2 min 50 s."""
SERVED_STEPS = 'aria-label="Stages of load 1"'


@pytest.mark.parametrize(
    ("ended", "heading"),
    [
        ({}, "The site serves load 1 until load 2 is ready"),
        ({"stop_serving": True}, "The site serves load 1 until load 2 starts storing its triples"),
        ({"failed_stage": JobStage.IMPORTS, "reason": "boom", "finished_at": NOW}, "The site still serves load 1"),
        (
            {"failed_stage": JobStage.IMPORTS, "reason": "cancelled by an admin", "finished_at": NOW},
            "The site still serves load 1",
        ),
    ],
    ids=["running", "running-stop-serving", "failed", "cancelled"],
)
def test_served_load_shown(ended: dict[str, Any], heading: str) -> None:
    """Check that the status shows the served load's times, file and triples below the latest one's, if it's another."""
    state = replace(JobState(2, JobStage.IMPORTS, NOW, stage_started_at=NOW, served=SERVED), **ended)
    latest, served = status_page(state).split('<div class="served-load">')
    assert 'aria-label="Load stages"' in latest and "served.ttl" not in latest
    assert f"{heading}</h2>" in served
    assert "Load 1 · started" in served and "· took 2 min 50 s</p>" in served
    assert SERVED_STEPS in served
    times = re.findall(r"took </span>([^<]+)</span>", served)
    assert times == ["3 s", "1 min 12 s", "8 s", "27 s", "1 min"]
    assert '<span class="step-note">ELK</span>' in served
    assert "File <code>served.ttl</code>, Turtle" in served and "1,234 triples loaded" in served
    ids = re.findall(r' id="([^"]+)"', latest + served)
    assert len(ids) == len(set(ids))
    assert set(re.findall(r'aria-describedby="([^"]+)"', latest + served)) <= set(ids)


@pytest.mark.parametrize(
    "state",
    [
        SERVED.job,
        JobState(1, JobStage.PRE_CACHING, NOW, served=replace(SERVED, usable=False)),
        JobState(1, JobStage.PRE_CACHING, NOW, NOW, JobStage.PRE_CACHING, "boom", served=replace(SERVED, usable=False)),
        JobState(2, JobStage.IMPORTS, NOW, served=replace(SERVED, usable=False)),
        JobState(2, JobStage.IMPORTS, NOW),
    ],
    ids=["ready", "rebuild", "failed-rebuild", "not-usable", "none-served"],
)
def test_served_load_not_shown(state: JobState) -> None:
    """Check that the status shows only the latest job if that's the load served, or the site serves none."""
    page = status_page(state)
    assert page.count('class="stepper"') == 1
    assert "served-load" not in page


def test_served_load_without_stage_times() -> None:
    """Check that a served load stored before stage times were recorded shows the time from its start to its end."""
    state = JobState(
        2, JobStage.IMPORTS, NOW, served=replace(SERVED, stage_seconds={}, ready_at=STARTED + timedelta(0, 9))
    )
    assert "· took 9 s</p>" in status_page(state)


@pytest.mark.parametrize(
    ("tables", "text"),
    [
        (FakeTables(Progress(triples=200, scanned=50)), 'id="cancel-usage-table"'),
        (FakeTables(failed=True), "The usage table's build failed"),
        (FakeTables(cancelled=True), "The usage table's build was cancelled"),
    ],
    ids=["running", "failed", "cancelled"],
)
def test_background_build_with_served_load(tables: FakeTables, text: str) -> None:
    """Check that the usage table's build is under the load it's of: the served one, if the latest is another."""
    failed = JobState(2, JobStage.IMPORTS, NOW, NOW, JobStage.IMPORTS, "boom", served=SERVED)
    latest, served = status_page(failed, tables).split('<div class="served-load">')
    assert "After publishing" not in latest and text not in latest
    assert "After publishing</h3>" in served and text in served
    ready = status_page(SERVED.job, tables)
    assert "After publishing</h2>" in ready and text in ready
