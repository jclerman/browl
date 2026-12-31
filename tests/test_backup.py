"""Tests for `browl backup` and `browl restore` (`browl/cli.py`, P-80), and the operator manual's scripts for the same.

They run in real Docker, on a stand-in for a deployment: services and volumes named as the packaged file's, but which
only sleep. `tests/test_cli.py` tests the `browl` command's other subcommands.
"""

import contextlib
import hashlib
import json
import os
import pty
import re
import signal
import subprocess
import sys
from collections.abc import Callable, Container, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from browl import cli
from browl.compose_models import ComposeConfig, Readiness, ServiceState
from tests.conftest import ROOT, skip_or_fail
from tests.helpers import serial, until_sync
from tests.test_cli import invoke
from tests.test_compose_models import CHECK, inspected

COMPOSE_TEXT = f"""
name: browl-test-backup-unset
services:
  app: &service
    image: {cli.ARCHIVER_IMAGE}
    command: [sleep, infinity]
    init: true
    network_mode: none
    volumes: [data:/data, fuseki:/fuseki, jobs:/jobs]
    depends_on:
      jobs-init:
        condition: service_completed_successfully
  fuseki:
    <<: *service
    depends_on: []
  jobs-init:
    image: {cli.ARCHIVER_IMAGE}
    command: ["true"]
    network_mode: none
volumes:
  data:
  fuseki:
  jobs:
"""
"""The stand-in for the packaged compose file.

Each test's `.env` names the project; the name here is one that no deployment has, in case the file isn't read. No
networks, as on Linux, a container's coming or going from one fails requests in the browser tests (`_start_fuseki`).
"""

OWNER = "10001:10001"
"""The user and group that own the stand-in's files, as the app's own do."""


@dataclass(frozen=True)
class Deployment:
    """A stand-in for a deployment, in the current directory.

    Attributes:
        project: Its Compose project.
        backups: A directory for its backups, which doesn't exist yet.
    """

    project: str
    backups: Path

    def compose(self, *args: str) -> str:
        """Run a Compose command on it, and return what it prints."""
        files = ["-f", str(cli.COMPOSE_FILE)]
        if Path(cli.OVERRIDE_FILE).exists():
            files += ["-f", cli.OVERRIDE_FILE]
        command = ["docker", "compose", "-p", self.project, *files, *args]
        result = subprocess.run(command, check=False, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        return result.stdout

    def sh(self, script: str) -> str:
        """Run a shell script in a container of its own on the volumes, and return what it prints."""
        return self.compose("run", "--rm", "--no-deps", "-T", "app", "sh", "-ec", script)

    def write(self, text: str) -> None:
        """Replace the volumes' content: a file on each holding `text`, in a directory, and a file named for it."""
        self.sh(
            "for v in data fuseki jobs; do find /$v -mindepth 1 -delete; mkdir /$v/sub; "
            f"echo {text} > /$v/sub/file; touch /$v/.only-{text}; chmod 600 /$v/sub/file; chown -R {OWNER} /$v; done"
        )

    def content(self) -> str:
        """Return the volumes' files, with their owners and modes, and their text."""
        return self.sh("find /data /fuseki /jobs -printf '%p %U:%G %m\\n' | sort; cat /*/sub/file")

    def running(self) -> set[str]:
        """Return the services that are running."""
        return set(self.compose("ps", "--services", "--status", "running").split())

    def containers(self) -> set[str]:
        """Return its containers' IDs."""
        return set(self.compose("ps", "--all", "--quiet").split())

    def inspect(self, service: str, template: str) -> str:
        """Return what `docker inspect` prints of a service's container, by a Go template."""
        return docker("inspect", "--format", template, self.compose("ps", "--all", "--quiet", service).strip())

    def backup(self) -> Path:
        """Back it up with `browl backup`, in a directory of its own, and return the backup's folder."""
        directory = self.backups / f"of-{serial()}"
        result = invoke(["backup", "--output-dir", str(directory)])
        assert result.exit_code == 0, result.output
        (folder,) = directory.iterdir()
        return folder


def docker(*args: str) -> str:
    """Run a Docker command, and return what it prints, stripped."""
    result = subprocess.run(["docker", *args], check=False, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@pytest.fixture
def stopped(compose: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Deployment]:
    """Yield a deployment that isn't running, its volumes holding "old", removed afterwards."""
    if subprocess.run(["docker", "info"], check=False, capture_output=True).returncode:
        skip_or_fail("Docker isn't running")
    compose_file = tmp_path / "packaged.yml"
    compose_file.write_text(COMPOSE_TEXT)
    monkeypatch.setattr(cli, "COMPOSE_FILE", compose_file)
    monkeypatch.delenv("COMPOSE_PROJECT_NAME", raising=False)
    directory = tmp_path / "deployment"
    directory.mkdir()
    monkeypatch.chdir(directory)
    checkout = hashlib.sha256(str(ROOT).encode()).hexdigest()[:8]  # another's tests may run at once
    deployment = Deployment(f"browl-test-backup-{checkout}-{serial()}", tmp_path / "backups")
    monkeypatch.setattr(cli, "ARCHIVER_NAME", f"{deployment.project}-archiver")
    (directory / ".env").write_text(f"COMPOSE_PROJECT_NAME={deployment.project}\n")
    remove = ("down", "--volumes", "--remove-orphans", "--timeout", "0")  # a one-off container counts as an orphan
    kill_archivers()  # what a killed run left
    deployment.compose(*remove)
    try:
        deployment.compose("up", "--no-start")
        deployment.write("old")
        yield deployment
    finally:
        try:
            wait_for_no_archiver()
        finally:
            kill_archivers()
            (directory / cli.OVERRIDE_FILE).unlink(missing_ok=True)  # which may leave a volume out
            deployment.compose(*remove)
    left = docker("volume", "ls", "--quiet", "--filter", f"name={deployment.project}_")
    assert not left, "Compose left a volume, as it does, without an error, if a container still uses it"


def archivers() -> list[str]:
    """Return the IDs of the test's archivers that are there."""
    return docker("ps", "--all", "--quiet", "--filter", f"name=^{cli.ARCHIVER_NAME}-").split()


def kill_archivers() -> None:
    """Remove the test's archivers, if any are left."""
    if left := archivers():
        subprocess.run(["docker", "rm", "--force", *left], check=False)


def wait_for_no_archiver() -> None:
    """Check that no archiver was left running, as Docker may still be removing one that has stopped."""
    until_sync(lambda: not archivers(), "the archivers to be gone")


@pytest.fixture
def deployment(stopped: Deployment) -> Deployment:
    """Return a running deployment, its volumes holding "old"."""
    stopped.compose("up", "--detach", "--wait")
    return stopped


def manual_script(command: str, project: str, backup: Path | None = None) -> str:
    """Return the script in the operator manual's Backups section that runs `command`, for `project`.

    `backup`, if given, replaces the example's folder.
    """
    section = (ROOT / "docs/manual/operator.md").read_text().split("\n## Backups\n")[1].split("\n## ")[0]
    (script,) = [
        block for block in re.findall(r"^```sh\n(.*?)^```$", section, re.MULTILINE | re.DOTALL) if command in block
    ]
    script, count = re.subn(r"^project=.*$", f"project={project}", script, flags=re.MULTILINE)
    assert count == 1
    if backup is not None:
        script, count = re.subn(r"^backup=.*$", f'backup="{backup}"', script, flags=re.MULTILINE)
        assert count == 1
    assert script.count("docker run ") == script.count("--network none")
    return script


def run_script(script: str, home: Path) -> None:
    """Run a shell script with `home` as the home directory, but for Docker's own settings."""
    subprocess.run(["bash", "-c", script], check=True, env=os.environ | home_variables(home))


def home_variables(home: Path) -> dict[str, str]:
    """Return the environment variables that make `home` the home directory, but for Docker's own settings."""
    return {"HOME": str(home), "DOCKER_CONFIG": os.environ.get("DOCKER_CONFIG", str(Path.home() / ".docker"))}


def record_compose(monkeypatch: pytest.MonkeyPatch, failing: Container[str] = ()) -> list[str]:
    """Return a list that gets each Compose command browl runs; those in `failing` fail, and do nothing."""
    composed: list[str] = []
    run = cli.ComposeStack.run

    def recorded(self: cli.ComposeStack, *args: str, **kwargs: bool) -> subprocess.CompletedProcess[str]:
        composed.append(args[0])
        if args[0] in failing:
            return subprocess.CompletedProcess(args, 1, "", "")
        return run(self, *args, **kwargs)

    monkeypatch.setattr(cli.ComposeStack, "run", recorded)
    return composed


CHANGED = "environment: {CHANGED: 'yes'}"
"""A change to the app's settings, for which Compose's `up` would recreate its container."""


def override_app(change: str) -> None:
    """Write an override file for the deployment, with `change` to its app."""
    Path(cli.OVERRIDE_FILE).write_text(f"services: {{app: {{{change}}}}}\n")


def fail_archiver(monkeypatch: pytest.MonkeyPatch, marker: str) -> None:
    """Make the archiver's script that contains `marker` fail once it has run, as when the disk fills up."""
    run_archiver = cli.run_archiver

    def failing(mounts: Sequence[str], script: str, *args: str, **kwargs: Any) -> bool:
        return run_archiver(mounts, f"{script}\nexit 1" if marker in script else script, *args, **kwargs)

    monkeypatch.setattr(cli, "run_archiver", failing)


def test_restore_brings_back_what_was_backed_up(deployment: Deployment) -> None:
    """Content, owners and modes come back, later files go, and the same containers run again."""
    old, containers = deployment.content(), deployment.containers()
    override_app(CHANGED)
    folder = deployment.backup()
    assert deployment.running() == {"app", "fuseki"}
    assert deployment.containers() == containers
    deployment.write("new")
    assert deployment.content() != old
    result = invoke(["restore", "--yes", str(folder)])
    assert result.exit_code == 0, result.output
    assert deployment.content() == old
    assert deployment.running() == {"app", "fuseki"}
    assert deployment.containers() == containers


def test_a_backup_is_the_users_alone(stopped: Deployment) -> None:
    """The folder is named with the project and the time, and only the user can read it and its archives."""
    folder = stopped.backup()
    assert re.fullmatch(rf"{stopped.project}-\d{{4}}-\d\d-\d\d-\d{{6}}", folder.name)
    assert folder.stat().st_mode & 0o777 == 0o700
    archives = {path.name: path.stat() for path in folder.iterdir()}
    assert {name: stat.st_mode & 0o777 for name, stat in archives.items()} == {
        "data.tar.gz": 0o600,
        "fuseki.tar.gz": 0o600,
        "jobs.tar.gz": 0o600,
    }
    assert {stat.st_uid for stat in archives.values()} == {os.getuid()}


def test_backup_starts_only_what_was_running(deployment: Deployment) -> None:
    """Services that weren't running before a backup stay stopped."""
    deployment.compose("stop", "--timeout", "0", "app")
    deployment.backup()
    assert deployment.running() == {"fuseki"}
    deployment.compose("stop", "--timeout", "0")
    deployment.backup()
    assert deployment.running() == set()


def test_env_file_names_the_deployment(stopped: Deployment) -> None:
    """`--env-file` finds the deployment, as for the other subcommands."""
    old = stopped.content()
    Path(".env").rename("prod.env")
    result = invoke(["backup", "--env-file", "prod.env", "--output-dir", str(stopped.backups)])
    assert result.exit_code == 0, result.output
    (folder,) = stopped.backups.iterdir()
    assert folder.name.startswith(f"{stopped.project}-")
    stopped.write("new")
    result = invoke(["restore", "--env-file", "prod.env", "--yes", str(folder)])
    assert result.exit_code == 0, result.output
    assert stopped.content() == old


def test_a_failed_backup_leaves_nothing_and_starts_the_services(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A backup that fails partway is an error, isn't kept, and the services run again."""
    fail_archiver(monkeypatch, "tar --numeric-owner -czf")
    result = invoke(["backup", "--output-dir", str(deployment.backups)])
    assert result.exit_code == 1, result.output
    assert f"the backup failed, and was removed: couldn't archive the volume {deployment.project}_data" in result.stderr
    assert list(deployment.backups.iterdir()) == []
    assert deployment.running() == {"app", "fuseki"}


@contextlib.contextmanager
def child(code: str, *args: str, **kwargs: Any) -> Iterator[subprocess.Popen[str]]:
    """Run Python `code` with `args` in a session of its own, which is killed at the end if it's still running."""
    process = subprocess.Popen(
        [sys.executable, "-c", code, *args],
        env=os.environ | {"PYTHONPATH": str(ROOT)},
        text=True,
        start_new_session=True,
        **kwargs,
    )
    try:
        yield process
    finally:
        with contextlib.suppress(ProcessLookupError, PermissionError):  # it has ended
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        for pipe in (process.stdout, process.stderr):
            if pipe is not None:
                pipe.close()


INTERRUPTED = """
import sys
from browl import cli
cli.ARCHIVER_NAME = sys.argv[1]
print(cli.run_archiver([], "echo started >&2; sleep 60; echo done >&2"))
"""
"""Runs a script that Ctrl-C has to stop, printing whether it succeeded."""


def test_ctrl_c_stops_the_archiver(stopped: Deployment) -> None:
    """Ctrl-C stops a script at once, not once its current command has ended, and browl goes on, to clean up."""
    with child(INTERRUPTED, cli.ARCHIVER_NAME, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
        assert process.stderr is not None
        assert process.stderr.readline() == "started\n"
        os.killpg(process.pid, signal.SIGINT)
        out, err = process.communicate(timeout=50)
    assert (process.returncode, out) == (0, "False\n"), err
    assert "done" not in err


SIGNALLED = """
import os, signal, subprocess, sys
from pathlib import Path
from browl import cli

compose_file, cli.ARCHIVER_NAME, moments, *argv = sys.argv[1:]
cli.COMPOSE_FILE = Path(compose_file)
moments = dict(moment.split("=") for moment in moments.split(","))
run_archiver, run = cli.run_archiver, cli.ComposeStack.run

def slow_archiver(mounts, script, *args, **kwargs):
    if "archiver" in moments:
        script = script.replace("tar --numeric-owner", "echo ready >&2; sleep 60; tar --numeric-owner", 1)
    return run_archiver(mounts, script, *args, **kwargs)

def signalled_run(self, *args, **kwargs):
    if name := moments.pop(args[0], None):
        os.kill(os.getpid(), signal.Signals[name])
        return subprocess.CompletedProcess(args, 130, "", "")
    return run(self, *args, **kwargs)

cli.run_archiver, cli.ComposeStack.run = slow_archiver, signalled_run
if os.isatty(0):  # make it the session's, so closing it hangs up
    import fcntl, termios
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)
cli.main(argv)
"""
"""Runs `browl` with the arguments after the first three: the compose file, `ARCHIVER_NAME`, and moments for signals.

Each moment is one of Compose's commands and a signal, which browl gets as it first runs that command, and which stops
Compose too, as a closed terminal's does. At `archiver`, the archiver says "ready", with a restore's volumes already
emptied, then waits for the test's signal.
"""


@pytest.mark.parametrize(
    ("moments", "status"),
    [
        ("archiver=SIGTERM", 143),
        ("archiver=SIGHUP", 129),
        ("archiver=SIGHUP,start=SIGTERM", 129),
        ("stop=SIGTERM", 143),
        ("start=SIGTERM", 143),
    ],
)
def test_a_signal_ends_a_backup_and_starts_the_services(deployment: Deployment, moments: str, status: int) -> None:
    """SIGTERM or SIGHUP, or both, at any step: the services run again, and nothing else is left."""
    argv = ["backup", "--output-dir", str(deployment.backups)]
    with child(SIGNALLED, str(cli.COMPOSE_FILE), cli.ARCHIVER_NAME, moments, *argv, stderr=subprocess.PIPE) as process:
        send_when_ready(process, moments)
        _, err = process.communicate(timeout=50)
    name = signal.Signals(status - 128).name
    assert (process.returncode, err.count("Error: ")) == (status, 1), err
    assert err.endswith(f"Error: the backup failed, and was removed: stopped by {name}\n")
    wait_for_no_archiver()
    assert list(deployment.backups.iterdir()) == []
    assert deployment.running() == {"app", "fuseki"}


def send_when_ready(process: subprocess.Popen[str], moments: str) -> None:
    """Send `SIGNALLED` its archiver's signal, if `moments` has one, once that's ready."""
    if name := dict(moment.split("=") for moment in moments.split(",")).get("archiver"):
        assert process.stderr is not None
        lines = iter(process.stderr.readline, "")
        assert any(line == "ready\n" for line in lines), "browl ended before the archiver was ready"
        process.send_signal(signal.Signals[name])


def test_a_closed_terminal_ends_a_backup_and_starts_the_services(deployment: Deployment) -> None:
    """As when an SSH session drops: browl, and the Docker commands it runs, get SIGHUP, and can't write any more."""
    argv = ["backup", "--output-dir", str(deployment.backups)]
    controller, terminal = pty.openpty()
    try:
        with child(
            SIGNALLED,
            str(cli.COMPOSE_FILE),
            cli.ARCHIVER_NAME,
            "archiver=SIGHUP",
            *argv,
            stdin=terminal,
            stdout=terminal,
            stderr=terminal,
        ) as process:
            os.close(terminal)
            terminal = -1
            shown = b""
            while b"ready" not in shown:
                shown += os.read(controller, 1000)
            os.close(controller)
            controller = -1
            assert process.wait(timeout=50) == 129
    finally:
        for descriptor in (controller, terminal):
            if descriptor != -1:
                os.close(descriptor)
    wait_for_no_archiver()
    assert list(deployment.backups.iterdir()) == []
    assert deployment.running() == {"app", "fuseki"}


@pytest.mark.parametrize("moments", ["stop=SIGTERM", "archiver=SIGTERM", "archiver=SIGHUP"])
def test_a_signal_during_a_restore(deployment: Deployment, moments: str) -> None:
    """Before the deletion, the services run again; after it, they stay stopped, and it says how to go on."""
    old = deployment.content()
    folder = deployment.backup()
    argv = ["restore", "--yes", str(folder)]
    with child(SIGNALLED, str(cli.COMPOSE_FILE), cli.ARCHIVER_NAME, moments, *argv, stderr=subprocess.PIPE) as process:
        send_when_ready(process, moments)
        _, err = process.communicate(timeout=50)
    name = moments.split("=")[1]
    assert process.returncode == 128 + signal.Signals[name], err
    wait_for_no_archiver()
    if moments.startswith("stop"):
        assert err.endswith(f"Error: nothing was deleted or restored: stopped by {name}\n")
        assert deployment.running() == {"app", "fuseki"}
    else:
        assert f"the restore failed (stopped by {name})" in err
        assert "run the same `browl restore` again" in err
        assert deployment.running() == set()
        assert invoke(argv).exit_code == 0
    assert deployment.content() == old


def test_an_ignored_hangup_stays_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    """`nohup browl backup` goes on after the terminal closes; and systems without SIGHUP have only SIGTERM."""
    termination = cli.Termination()
    before = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        with termination.handled(), termination.raised():
            signal.raise_signal(signal.SIGHUP)
    finally:
        signal.signal(signal.SIGHUP, before)
    monkeypatch.delattr(signal, "SIGHUP")
    with pytest.raises(cli.CliError, match="stopped by SIGTERM"), termination.handled(), termination.raised():
        signal.raise_signal(signal.SIGTERM)


SLOW_TO_STOP = """
services:
  fuseki:
    command: [sh, -c, "trap 'echo stopping; sleep 3; exit' TERM; while :; do sleep 0.1; done"]
"""


def test_ctrl_c_while_the_services_stop(stopped: Deployment, monkeypatch: pytest.MonkeyPatch) -> None:
    """Docker goes on stopping a service after Ctrl-C, so browl waits for that before starting it again."""
    Path(cli.OVERRIDE_FILE).write_text(SLOW_TO_STOP)
    stopped.compose("up", "--detach", "--wait")
    before = stopped.inspect("fuseki", "{{.State.StartedAt}}")
    container = stopped.compose("ps", "--quiet", "fuseki").strip()
    run = cli.ComposeStack.run
    interrupted: list[int] = []

    def interrupted_once(self: cli.ComposeStack, *args: str, **kwargs: bool) -> subprocess.CompletedProcess[str]:
        if args[0] != "stop" or interrupted:
            return run(self, *args, **kwargs)
        with subprocess.Popen(self.command(*args), start_new_session=True) as process:
            until_sync(lambda: "stopping" in docker("logs", container), "the service to be stopping")
            os.killpg(process.pid, signal.SIGINT)
        interrupted.append(process.returncode)
        return subprocess.CompletedProcess(args, process.returncode, "", "")

    monkeypatch.setattr(cli.ComposeStack, "run", interrupted_once)
    result = invoke(["backup", "--output-dir", str(stopped.backups)])
    assert result.exit_code == 1, result.output
    assert interrupted != [0]
    assert "the backup failed, and was removed: couldn't stop the services" in result.stderr
    assert stopped.running() == {"app", "fuseki"}
    assert stopped.inspect("fuseki", "{{.State.StartedAt}}") != before


def test_the_archivers_output_goes_only_to_its_file(
    stopped: Deployment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All of it, and none to the container's log, which would hold the backup too; and it has no network."""
    run, settings = subprocess.run, []

    def inspected(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        if command[:2] == ["docker", "start"]:
            template = "{{.HostConfig.LogConfig.Type}} {{.HostConfig.NetworkMode}}"
            settings.append(run(["docker", "inspect", "--format", template, command[-1]], capture_output=True).stdout)
        return run(command, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(cli.subprocess, "run", inspected)
        assert cli.run_archiver([], "head -c 30000000 /dev/zero", output=tmp_path / "output")
    assert settings == [b"none none\n"]
    assert (tmp_path / "output").stat().st_size == 30_000_000


def test_the_services_are_stopped_while_archiving(deployment: Deployment, monkeypatch: pytest.MonkeyPatch) -> None:
    """And the folder's name says it's unfinished."""
    run_archiver = cli.run_archiver
    seen = []

    def watched(*args: Any, **kwargs: Any) -> bool:
        (folder,) = deployment.backups.iterdir()
        seen.append((deployment.running(), folder.suffix))
        return run_archiver(*args, **kwargs)

    monkeypatch.setattr(cli, "run_archiver", watched)
    result = invoke(["backup", "--output-dir", str(deployment.backups)])
    assert result.exit_code == 0, result.output
    assert seen == [(set(), ".partial")] * len(cli.BACKUP_VOLUMES)


def test_services_started_while_archiving_fail_the_backup(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As by another backup that ends first: the archives may be of a running store."""
    run_archiver = cli.run_archiver

    def overlapped(*args: Any, **kwargs: Any) -> bool:
        deployment.compose("start", "fuseki")
        return run_archiver(*args, **kwargs)

    monkeypatch.setattr(cli, "run_archiver", overlapped)
    result = invoke(["backup", "--output-dir", str(deployment.backups)])
    assert result.exit_code == 1, result.output
    assert "and was removed: fuseki started before the archives were complete" in result.stderr
    assert list(deployment.backups.iterdir()) == []
    assert deployment.running() == {"app", "fuseki"}


def test_a_service_docker_keeps_restarting_counts_as_running(stopped: Deployment) -> None:
    """So a backup stops it, and starts it again."""
    Path(cli.OVERRIDE_FILE).write_text('services: {app: {command: ["false"], restart: always}}\n')
    stopped.compose("up", "--detach")
    stack, _ = cli.deployment(None)

    def restarting() -> str:
        """Return how many times it has been restarted, if it's waiting for the next."""
        state = stopped.inspect("app", "{{.State.Restarting}} {{.RestartCount}}")
        return state if state.startswith("true") else ""

    def seen() -> bool:
        """Check the services at a time when it was waiting throughout."""
        before = restarting()
        services = cli.running_services(stack)
        if not before or restarting() != before:
            return False
        assert set(services) == {"app", "fuseki"}
        return True

    until_sync(seen, "Docker to restart the service")


def test_a_pruned_jobs_init_is_found_before_stopping_anything(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the container of a service that others need to start, they couldn't be started again."""
    folder = deployment.backup()
    deployment.compose("rm", "--force", "jobs-init")
    composed = record_compose(monkeypatch)
    for argv in (["backup", "--output-dir", str(deployment.backups / "refused")], ["restore", "--yes", str(folder)]):
        result = invoke(argv)
        assert result.exit_code == 1, result.output
        assert "nothing was stopped" in result.stderr
        assert "jobs-init has no container" in result.stderr
        assert "Create it with `browl up`, or `make up` in a clone" in result.stderr
    assert not {"stop", "start"} & set(composed)
    assert not (deployment.backups / "refused").exists()
    deployment.compose("stop", "--timeout", "0")
    deployment.backup()  # which needs to start nothing
    deployment.compose("up", "--no-start")
    result = invoke(["restore", "--yes", str(folder)])
    assert result.exit_code == 0, result.output
    assert deployment.running() == {"app", "fuseki"}


def test_a_deployment_with_only_some_services(stopped: Deployment) -> None:
    """One that `browl compose up fuseki` started is backed up and restored, and still has only that service."""
    stopped.compose("down")
    stopped.compose("up", "--detach", "--wait", "fuseki")
    result = invoke(["restore", "--yes", str(stopped.backup())])
    assert result.exit_code == 0, result.output
    assert stopped.running() == {"fuseki"}
    assert len(stopped.containers()) == 1


@pytest.mark.parametrize(
    ("command", "failing", "expected"),
    [
        ("backup", "stop", "the backup failed, and was removed: couldn't stop the services"),
        ("backup", "start", "the backup is complete, but the services didn't start again: start them with `browl up`"),
        ("restore", "stop", "nothing was deleted or restored: couldn't stop the services"),
        ("restore", "start", "the backup is restored, but the services didn't start: start them with `browl up`"),
    ],
)
def test_services_that_dont_stop_or_start(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch, command: str, failing: str, expected: str
) -> None:
    """Either is an error, reported once, and nothing is deleted from under services that didn't stop."""
    old = deployment.content()
    argv = [command, "--output-dir", str(deployment.backups)]
    if command == "restore":
        argv = [command, "--yes", str(deployment.backup())]
        deployment.write("new")
    current = deployment.content()
    with monkeypatch.context() as patch:
        record_compose(patch, failing={failing})
        result = invoke(argv)
    assert result.exit_code == 1, result.output
    assert result.stderr.startswith(f"Error: {expected}")
    assert result.stderr.count("start") == expected.count("start")
    if command == "backup":
        assert len(list(deployment.backups.iterdir())) == (failing == "start")
    assert deployment.running() == ({"app", "fuseki"} if failing == "stop" else set())
    assert deployment.content() == (old if (command, failing) == ("restore", "start") else current)


UNHEALTHY = {
    "exits": ('command: [sh, -c, "exit 3"]', "app exited with status 3"),
    "restarts": (
        'command: [sh, -c, "exit 3"], restart: always, healthcheck: {test: ["CMD", "true"], interval: 1s}',
        "app is restarting (unhealthy)",
    ),
    "unhealthy": ('healthcheck: {test: ["CMD", "false"], interval: 100ms, retries: 1}', "app is running (unhealthy)"),
    "too slow": ('healthcheck: {test: ["CMD", "false"], interval: 1h}', "app is running (starting)"),
}
"""Changes to the stand-in's app that keep it from being healthy, and what's said of it."""
UNSEEN = "browl didn't see the site become healthy"
"""What the errors say of the site, whatever ended the wait."""


@pytest.mark.parametrize("command", ["backup", "restore"])
@pytest.mark.parametrize("how", UNHEALTHY)
def test_services_that_start_but_arent_healthy(
    stopped: Deployment, monkeypatch: pytest.MonkeyPatch, command: str, how: str
) -> None:
    """An error, though the backup is complete or restored, and the containers are the same ones (#385)."""
    old, folder = stopped.content(), stopped.backup()
    change, state = UNHEALTHY[how]
    override_app(change)
    stopped.compose("up", "--no-start")
    containers = stopped.containers()
    override_app(f"{change}, {CHANGED}")
    argv, done = ["restore", "--yes", str(folder)], "the backup is restored"
    if command == "restore":
        stopped.write("new")
    else:
        argv, done = ["backup", "--output-dir", str(stopped.backups / "new")], "the backup is complete"
        # As if the app had been running before, though one that exits wouldn't be; then none, while archiving.
        answers = iter([["app", "fuseki"], []])
        monkeypatch.setattr(cli, "running_services", lambda stack: next(answers))
    monkeypatch.setattr(cli, "WAIT_TIMEOUT_S", 3 if how == "too slow" else 60)
    result = invoke(argv)
    assert result.exit_code == 1, result.output
    assert f"Error: {done}, but {UNSEEN}: {state}" in result.stderr
    assert result.stderr.endswith("See `browl status` and `browl logs app`\n")
    assert "services are healthy" not in result.stdout
    assert stopped.containers() == containers
    if command == "backup":
        (made,) = (stopped.backups / "new").iterdir()
        assert not made.name.endswith(cli.PARTIAL_SUFFIX)
    assert stopped.content() == old


def test_a_restore_waits_until_the_services_are_healthy(stopped: Deployment) -> None:
    """It reports success only then, not once they've started."""
    folder = stopped.backup()
    Path(cli.OVERRIDE_FILE).write_text(
        "services: {app: {command: [sh, -c, 'rm -f /tmp/up; sleep 3; touch /tmp/up; sleep infinity'], "
        "healthcheck: {test: [CMD, test, -e, /tmp/up], interval: 500ms, retries: 100}}}\n"
    )
    stopped.compose("up", "--no-start")
    result = invoke(["restore", "--yes", str(folder)])
    assert result.exit_code == 0, result.output
    assert result.stdout.endswith("The backup is restored, and the services are healthy.\n")
    assert stopped.inspect("app", "{{.State.Health.Status}}") == "healthy"


def test_a_leftover_one_off_container_isnt_judged(deployment: Deployment) -> None:
    """One that `browl compose run` left, without `--rm`, has its service's label, but isn't the service's own."""
    deployment.compose("run", "--no-deps", "-T", "app", "sh", "-c", "exit 0")
    folder = deployment.backup()
    result = invoke(["restore", "--yes", str(folder)])
    assert result.exit_code == 0, result.output


SIGNALS = pytest.mark.parametrize(
    ("signum", "status", "why"),
    [(signal.SIGTERM, 143, "stopped by SIGTERM"), (signal.SIGINT, 1, "interrupted")],
)
"""Signals that end a command, with its exit status, and the reason it gives."""


@contextlib.contextmanager
def python_ctrl_c() -> Iterator[None]:
    """Have Python's own handler for Ctrl-C meanwhile: a shell has a background job, such as a test run, ignore it."""
    before = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, before)


@SIGNALS
def test_a_signal_ends_the_wait(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch, signum: signal.Signals, status: int, why: str
) -> None:
    """The backup is kept, and the message says so."""
    waiting = ServiceState("app", Readiness.WAITING, "is running (starting)")
    monkeypatch.setattr(cli, "service_states", lambda *args: [waiting])
    monkeypatch.setattr(cli, "WAIT_TIMEOUT_S", 5)
    slept = []

    def signalled(seconds: float) -> None:
        slept.append(seconds)
        signal.raise_signal(signum)

    with python_ctrl_c(), monkeypatch.context() as patch:  # not for the fixture's cleanup, which sleeps too
        patch.setattr(cli.time, "sleep", signalled)
        result = invoke(["backup", "--output-dir", str(deployment.backups)])
    assert slept == [cli.POLL_S], "the wait went on after the signal"
    assert result.exit_code == status, result.output
    assert result.stderr == f"Error: the backup is complete, but {UNSEEN}: {why}\n"
    assert len(list(deployment.backups.iterdir())) == 1
    assert deployment.running() == {"app", "fuseki"}


CONFIG = ComposeConfig.model_validate({"name": "browl-test", "services": {"app": {}, "fuseki": {}}})
"""The config of a deployment that isn't there, for the tests of the wait without Docker."""

type Answer = Callable[[], subprocess.CompletedProcess[str]]


def answer(out: str = "", err: str = "", status: int = 0) -> Answer:
    """Return a command's result, as `stub_docker` takes it."""
    return lambda: subprocess.CompletedProcess([], status, out, err)


def stub_docker(monkeypatch: pytest.MonkeyPatch, ps: Answer, inspect: Answer) -> None:
    """Have browl get these results of `docker ps` and `docker inspect`, and fail the test if it runs another."""
    answers = {"ps": ps, "inspect": inspect}
    monkeypatch.setattr(cli.subprocess, "run", lambda command, **kwargs: answers[command[1]]())


def fail_if_sleeping(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the test if browl polls again."""
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: pytest.fail("the wait went on"))


def wait_error(done: str = "it's done") -> cli.CliError:
    """Wait for `CONFIG`'s services, and return the error that ends the wait."""
    with pytest.raises(cli.CliError) as error:
        cli.wait_until_healthy(CONFIG, list(CONFIG.services), done)
    return error.value


def test_a_failed_service_ends_the_wait_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Not after `WAIT_TIMEOUT_S`; and the message names every service that isn't up."""
    stub_docker(monkeypatch, answer("0 app\n"), answer(json.dumps(inspected("exited", None, 3))))
    fail_if_sleeping(monkeypatch)
    assert wait_error().message == (
        f"it's done, but {UNSEEN}: app exited with status 3, fuseki has no container. "
        "See `browl status` and `browl logs app fuseki`"
    )


def test_every_container_of_a_scaled_service_is_judged(monkeypatch: pytest.MonkeyPatch) -> None:
    """One that failed isn't hidden by one that's healthy."""
    containers = [inspected("exited", None, 3), inspected("running", "healthy", test=CHECK)]
    printed = "\n".join(map(json.dumps, containers))
    stub_docker(monkeypatch, answer("0 app\n1 app\n"), answer(printed))
    fail_if_sleeping(monkeypatch)
    assert "app exited with status 3" in wait_error().message


def test_docker_failing_ends_the_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """As when a container is removed between the two commands."""
    stub_docker(monkeypatch, answer("0 app\n"), answer(err="No such container: 0\n", status=1))
    fail_if_sleeping(monkeypatch)
    expected = f"it's done, but {UNSEEN}: couldn't read the containers' states: No such container: 0"
    assert wait_error().message == expected


@pytest.mark.parametrize("stalled", ["ps", "inspect"])
def test_docker_not_answering_ends_the_wait(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stalled: str) -> None:
    """The time limit holds for each command, not only between them."""
    stub = tmp_path / "docker"
    stub.write_text(f'#!/bin/sh\nif [ "$1" = {stalled} ]; then exec sleep 30; fi\necho 0 app\n')
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    monkeypatch.setattr(cli, "WAIT_TIMEOUT_S", 0.5)
    monkeypatch.setattr(cli, "MIN_ANSWER_S", 0.1)
    assert wait_error().message == f"it's done, but {UNSEEN}: `docker {stalled}` didn't answer in time"


@SIGNALS
@pytest.mark.parametrize("during", ["ps", "inspect"])
def test_a_signal_ends_a_docker_command_of_the_wait(
    monkeypatch: pytest.MonkeyPatch, signum: signal.Signals, status: int, why: str, during: str
) -> None:
    """At once, not once Docker has answered."""
    answered = []

    def signalled() -> subprocess.CompletedProcess[str]:
        signal.raise_signal(signum)
        answered.append(during)
        return answer()()

    listed = answer("0 app\n")
    stub_docker(monkeypatch, signalled if during == "ps" else listed, signalled)
    fail_if_sleeping(monkeypatch)
    with python_ctrl_c(), cli.TERMINATION.handled():
        error = wait_error()
    assert (error.message, error.exit_code) == (f"it's done, but {UNSEEN}: {why}", status)
    assert answered == []


def test_a_signal_before_the_wait(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """Nothing is printed, as the terminal may be gone, nor Docker asked."""
    unasked = answer(err="asked", status=1)
    stub_docker(monkeypatch, unasked, unasked)
    with cli.TERMINATION.handled():
        signal.raise_signal(signal.SIGHUP)
        error = wait_error()
    assert (error.message, error.exit_code) == (f"it's done, but {UNSEEN}: stopped by SIGHUP", 129)
    assert capsys.readouterr().out == ""


def test_an_optional_dependency_needs_no_container() -> None:
    """Compose starts a service without one that isn't `required`, so it doesn't stop a backup."""

    def config(required: bool) -> ComposeConfig:
        services = {"app": {"depends_on": {"sandbox": {"required": required}}}, "sandbox": {}}
        return ComposeConfig.model_validate({"name": "browl-test", "services": services})

    cli.check_startable(config(required=False), ["app"], ["app"])
    with pytest.raises(cli.CliError, match="sandbox has no container"):
        cli.check_startable(config(required=True), ["app"], ["app"])


def test_a_config_browl_cant_read_stops_nothing(deployment: Deployment, monkeypatch: pytest.MonkeyPatch) -> None:
    """An error that says where, but shows none of the config, which holds the deployment's secrets."""
    folder = deployment.backup()
    composed = record_compose(monkeypatch)
    printed = '{"name": "browl", "services": {"app": {"depends_on": {"fuseki": {"condition": "hunter2"}}}}}'
    monkeypatch.setattr(cli, "compose_output", lambda stack, *args: printed)
    for argv in (["backup", "--output-dir", str(deployment.backups / "refused")], ["restore", "--yes", str(folder)]):
        result = invoke(argv)
        assert result.exit_code == 1, result.output
        assert result.stderr.startswith(
            "Error: browl can't read what `docker compose config` printed: services.app.depends_on.fuseki.condition: "
        )
        assert "hunter2" not in result.output
    assert not {"stop", "start"} & set(composed)
    assert not (deployment.backups / "refused").exists()


def test_a_failed_backup_whose_services_dont_start_says_both(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In one message."""
    fail_archiver(monkeypatch, "tar --numeric-owner -czf")
    record_compose(monkeypatch, failing={"start"})
    result = invoke(["backup", "--output-dir", str(deployment.backups)])
    assert result.exit_code == 1, result.output
    assert result.stderr.count("Error: ") == 1
    assert (
        f"couldn't archive the volume {deployment.project}_data. Also, the services didn't start again: "
        "start them with `browl up`" in result.stderr
    )


def test_problems_found_before_stopping_anything(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A folder that's there already or can't be made, and an image that can't be pulled."""

    class Now(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> "Now":
            return cls(2026, 1, 31, 9, 30, tzinfo=tz)

    monkeypatch.setattr(cli, "datetime", Now)
    argv = ["backup", "--output-dir", str(deployment.backups)]
    folder = deployment.backups / f"{deployment.project}-2026-01-31-093000"
    folder.mkdir(parents=True)
    composed = record_compose(monkeypatch)
    result = invoke(argv)
    assert (result.exit_code, result.stderr) == (1, f"Error: there's a backup in {folder} already: try again\n")
    (tmp_path / "file").touch()
    result = invoke(["backup", "--output-dir", str(tmp_path / "file" / "backups")])
    assert result.exit_code == 1, result.output
    assert "couldn't make the backup's folder" in result.stderr
    monkeypatch.setattr(cli, "ARCHIVER_IMAGE", "browl-test/NONE")  # no valid name, so it fails at once
    for command in (argv, ["restore", "--yes", str(tmp_path)]):
        result = invoke(command)
        assert result.exit_code == 1, result.output
        assert "couldn't pull browl-test/NONE" in result.stderr
    assert not {"stop", "start"} & set(composed)
    assert list(deployment.backups.iterdir()) == [folder]


def test_backups_go_to_the_home_directory(stopped: Deployment, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """By default; and it prints where the backup is, and its archives' sizes."""
    for name, value in home_variables(tmp_path).items():
        monkeypatch.setenv(name, value)
    result = invoke(["backup"])
    assert result.exit_code == 0, result.output
    (folder,) = (tmp_path / "browl-backups").iterdir()
    summary = rf"The backup is in {re.escape(str(folder))}:\n  data\.tar\.gz  \d+ kB\n  fuseki\.tar\.gz  \d+ kB\n"
    summary += r"  jobs\.tar\.gz  \d+ kB\n"
    assert re.search(summary + r"\Z", result.stdout)


def test_a_folder_whose_name_docker_would_split(stopped: Deployment) -> None:
    """Docker reads a mount as CSV, where commas and quotes have a meaning."""
    result = invoke(["backup", "--output-dir", str(stopped.backups / 'a, "b"')])
    assert result.exit_code == 0, result.output
    (folder,) = (stopped.backups / 'a, "b"').iterdir()
    result = invoke(["restore", "--yes", str(folder)])
    assert result.exit_code == 0, result.output


def test_a_host_directory_in_a_volumes_place_is_an_error(stopped: Deployment, tmp_path: Path) -> None:
    """Only volumes are backed up."""
    stopped.compose("down")
    services = "".join(f"  {name}: {{volumes: ['./host:/data']}}\n" for name in ("app", "fuseki"))
    Path(cli.OVERRIDE_FILE).write_text(f"services:\n{services}")
    for argv in (["backup", "--output-dir", str(stopped.backups)], ["restore", "--yes", str(tmp_path)]):
        result = invoke(argv)
        assert result.exit_code == 1, result.output
        assert f"Error: the deployment {stopped.project} doesn't use the volume data, as when" in result.stderr


def test_the_archives_names_have_one_source(stopped: Deployment, monkeypatch: pytest.MonkeyPatch) -> None:
    """Whatever `archive_name` calls them, `browl restore` finds and unpacks them."""
    monkeypatch.setattr(cli, "archive_name", lambda volume: f"{volume}-archive.tgz")
    old = stopped.content()
    folder = stopped.backup()
    assert {path.name for path in folder.iterdir()} == {"data-archive.tgz", "fuseki-archive.tgz", "jobs-archive.tgz"}
    stopped.write("new")
    result = invoke(["restore", "--yes", str(folder)])
    assert result.exit_code == 0, result.output
    assert stopped.content() == old


@pytest.mark.parametrize(
    ("archive", "size", "reason"),
    [
        ("data.tar.gz", 100, "can't be read back"),
        ("fuseki.tar.gz", 100, "can't be read back"),
        ("fuseki.tar.gz", 0, "is empty"),
        ("jobs.tar.gz", 100, "can't be read back"),
    ],
)
def test_a_backup_that_cant_be_read_back_is_a_failure(
    stopped: Deployment, monkeypatch: pytest.MonkeyPatch, archive: str, size: int, reason: str
) -> None:
    """The archives are checked, so one cut short is reported, though tar succeeded."""
    write_archives = cli.write_archives

    def cut_short(stack: cli.ComposeStack, volumes: dict[str, str], folder: Path) -> None:
        write_archives(stack, volumes, folder)
        os.truncate(folder / archive, size)

    monkeypatch.setattr(cli, "write_archives", cut_short)
    result = invoke(["backup", "--output-dir", str(stopped.backups)])
    assert result.exit_code == 1, result.output
    assert f"the backup failed, and was removed: {archive} {reason}" in result.stderr
    assert list(stopped.backups.iterdir()) == []


@pytest.mark.parametrize(
    ("name", "damage"),
    [
        ("data.tar.gz", "missing"),
        ("fuseki.tar.gz", "missing"),
        ("data.tar.gz", "cut short"),
        ("fuseki.tar.gz", "cut short"),
        ("fuseki.tar.gz", "not an archive"),
        ("jobs.tar.gz", "cut short"),
    ],
)
def test_restore_refuses_a_bad_backup_before_stopping_anything(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch, name: str, damage: str
) -> None:
    """With an archive missing or damaged, the deployment goes on as it was."""
    folder = deployment.backup()
    deployment.write("new")
    new = deployment.content()
    archive = folder / name
    if damage == "missing":
        archive.unlink()
    elif damage == "cut short":
        os.truncate(archive, archive.stat().st_size - 10)
    else:
        archive.write_text("not an archive")
    composed = record_compose(monkeypatch)
    result = invoke(["restore", "--yes", str(folder)])
    assert result.exit_code == 1, result.output
    assert (f"isn't a complete backup: it has no {name}" if damage == "missing" else "damaged") in result.stderr
    assert composed == ["config"]
    assert deployment.content() == new
    assert deployment.running() == {"app", "fuseki"}


@pytest.mark.parametrize("answer", ["n\n", "\n", ""])
def test_restore_deletes_nothing_unless_confirmed(deployment: Deployment, answer: str) -> None:
    """It names the deployment and volumes, then asks; "no", the default, and no answer change nothing."""
    folder = deployment.backup()
    deployment.write("new")
    new = deployment.content()
    result = invoke(["restore", str(folder)], input=answer)
    assert result.exit_code == 1, result.output
    project = deployment.project
    volumes = f"{project}_data and {project}_fuseki and {project}_jobs"
    assert f"the volumes {volumes} of the deployment {project} " in result.stdout
    assert "is left as it is" not in result.stdout
    assert deployment.content() == new
    assert deployment.running() == {"app", "fuseki"}


def test_a_failed_restore_leaves_the_services_stopped_and_can_be_run_again(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a failure past the deletion, it says how to continue; running it again restores and starts."""
    old = deployment.content()
    folder = deployment.backup()
    with monkeypatch.context() as patch:
        fail_archiver(patch, "-delete")
        result = invoke(["restore", str(folder)], input="y\n")
    assert result.exit_code == 1, result.output
    assert "its services are left stopped: fix the cause, then run the same `browl restore` again" in result.stderr
    assert deployment.running() == set()
    result = invoke(["restore", str(folder)], input="y\n")
    assert result.exit_code == 0, result.output
    assert deployment.content() == old
    assert deployment.running() == {"app", "fuseki"}


def test_restore_empties_every_volume_before_it_unpacks_any(
    stopped: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """So a failure never leaves one's old data with another's new."""
    folder = stopped.backup()
    run_archiver = cli.run_archiver

    def failing(mounts: Sequence[str], script: str, *args: str, **kwargs: Any) -> bool:
        return run_archiver(mounts, script.replace("tar --numeric-owner -xzpf", "exit 1; tar -xzpf"), *args, **kwargs)

    monkeypatch.setattr(cli, "run_archiver", failing)
    result = invoke(["restore", "--yes", str(folder)])
    assert result.exit_code == 1, result.output
    assert stopped.sh("find /data /fuseki /jobs -mindepth 1") == ""


@pytest.mark.parametrize("by", ["command", "script"])
def test_a_backup_without_the_jobs_volume(deployment: Deployment, tmp_path: Path, by: str) -> None:
    """One the manual's script made up to 0.3.0: the other volumes are restored, and `jobs` is left as it is."""
    folder = deployment.backup()
    (folder / "jobs.tar.gz").unlink()
    deployment.write("new")
    if by == "command":
        result = invoke(["restore", "--yes", str(folder)])
        assert result.exit_code == 0, result.output
        project = deployment.project
        assert f"the volumes {project}_data and {project}_fuseki of the deployment {project} " in result.stdout
        assert f"The backup has no jobs.tar.gz, as when an older script made it, so {project}_jobs is left" in (
            result.stdout
        )
    else:
        run_script(manual_script("tar -xzpf", deployment.project, folder), home=tmp_path)
    assert deployment.sh("cat /data/sub/file /fuseki/sub/file /jobs/sub/file").split() == ["old", "old", "new"]
    assert deployment.running() == {"app", "fuseki"}


def test_restore_without_containers_says_how_to_start(stopped: Deployment) -> None:
    """After `browl down`, which leaves the volumes, a deployment can be backed up and restored."""
    old = stopped.content()
    stopped.compose("down")
    folder = stopped.backup()
    result = invoke(["restore", "--yes", str(folder)])
    assert result.exit_code == 0, result.output
    assert "Start the deployment with `browl up`" in result.stdout
    assert stopped.content() == old


def test_no_deployment_is_an_error(stopped: Deployment, tmp_path: Path) -> None:
    """In a directory that isn't a deployment's, no volumes are created, or folder made."""
    Path(".env").write_text(f"COMPOSE_PROJECT_NAME={stopped.project}-none\n")
    for argv in (["backup", "--output-dir", str(stopped.backups)], ["restore", "--yes", str(tmp_path)]):
        result = invoke(argv)
        assert result.exit_code == 1, result.output
        assert f"the deployment {stopped.project}-none has no volume {stopped.project}-none_data" in result.stderr
    assert not stopped.backups.exists()
    found = subprocess.run(["docker", "volume", "ls", "--quiet"], check=True, capture_output=True, text=True).stdout
    assert f"{stopped.project}-none" not in found


def test_the_manuals_scripts_and_the_commands_read_each_others_backups(deployment: Deployment, tmp_path: Path) -> None:
    """`browl restore` restores a backup the operator manual's script made, and the manual's a `browl backup`."""
    old = deployment.content()
    run_script(manual_script("tar -czf", deployment.project), home=tmp_path)
    (folder,) = (tmp_path / "browl-backups").iterdir()
    deployment.write("new")
    new = deployment.content()
    commands_folder = deployment.backup()
    result = invoke(["restore", "--yes", str(folder)])
    assert result.exit_code == 0, result.output
    assert deployment.content() == old
    run_script(manual_script("tar -xzpf", deployment.project, commands_folder), home=tmp_path)
    assert deployment.content() == new
    assert deployment.running() == {"app", "fuseki"}


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["backup"], "BROWL backup\n"),
        (["restore", "BACKUP=/some/a folder"], "BROWL restore /some/a folder\n"),
        (["restore", "BACKUP=~/browl-backups/x"], "BROWL restore /home/me/browl-backups/x\n"),
    ],
)
def test_make_targets_run_the_commands(make: None, argv: list[str], expected: str) -> None:
    """`make backup` and `make restore BACKUP=…` run the `browl` command, or the one `BROWL` names."""
    command = ["make", "--silent", *argv, "BROWL=echo BROWL", "HOME=/home/me"]
    result = subprocess.run(command, cwd=ROOT, check=False, capture_output=True, text=True)
    assert (result.returncode, result.stdout) == (0, expected), result.stderr


def test_make_restore_needs_a_folder(make: None) -> None:
    """`make restore` alone says how to name the backup."""
    result = subprocess.run(["make", "restore", "BROWL=false"], cwd=ROOT, check=False, capture_output=True, text=True)
    assert result.returncode != 0
    assert "usage: make restore BACKUP=" in result.stderr
