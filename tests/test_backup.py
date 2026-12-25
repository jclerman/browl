"""Tests for `browl backup` and `browl restore` (`browl/cli.py`, P-80), and the operator manual's scripts for the same.

They run in real Docker, on a stand-in for a deployment: services and volumes named as the packaged file's, but which
only sleep. `tests/test_cli.py` tests the `browl` command's other subcommands.
"""

import os
import re
import shutil
import signal
import subprocess
import sys
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from browl import cli
from tests.conftest import ROOT, skip_or_fail
from tests.helpers import serial
from tests.test_cli import invoke

COMPOSE_TEXT = f"""
name: browl
services:
  app: &service
    image: {cli.ARCHIVER_IMAGE}
    command: [sleep, infinity]
    init: true
    volumes: [data:/data, fuseki:/fuseki]
  fuseki: *service
volumes:
  data:
  fuseki:
"""
"""The stand-in for the packaged compose file."""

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
        command = ["docker", "compose", "-p", self.project, "-f", str(cli.COMPOSE_FILE), *args]
        result = subprocess.run(command, check=False, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        return result.stdout

    def sh(self, script: str) -> str:
        """Run a shell script in a container of its own on the volumes, and return what it prints."""
        return self.compose("run", "--rm", "--no-deps", "-T", "app", "sh", "-ec", script)

    def write(self, text: str) -> None:
        """Replace the volumes' content: a file on each holding `text`, in a directory, and a file named for it."""
        self.sh(
            "for v in data fuseki; do find /$v -mindepth 1 -delete; mkdir /$v/sub; "
            f"echo {text} > /$v/sub/file; touch /$v/.only-{text}; chmod 600 /$v/sub/file; chown -R {OWNER} /$v; done"
        )

    def content(self) -> str:
        """Return the volumes' files, with their owners and modes, and their text."""
        return self.sh("find /data /fuseki -printf '%p %U:%G %m\\n' | sort; cat /data/sub/file /fuseki/sub/file")

    def running(self) -> set[str]:
        """Return the services that are running."""
        return set(self.compose("ps", "--services", "--status", "running").split())

    def containers(self) -> set[str]:
        """Return its containers' IDs."""
        return set(self.compose("ps", "--all", "--quiet").split())

    def backup(self) -> Path:
        """Back it up with `browl backup`, and return the backup's folder."""
        before = set(self.backups.iterdir()) if self.backups.exists() else set()
        result = invoke(["backup", "--output-dir", str(self.backups)])
        assert result.exit_code == 0, result.output
        (folder,) = set(self.backups.iterdir()) - before
        return folder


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
    deployment = Deployment(f"browl-test-backup-{serial()}", tmp_path / "backups")
    (directory / ".env").write_text(f"COMPOSE_PROJECT_NAME={deployment.project}\n")
    remove = ("down", "--volumes", "--timeout", "0")
    deployment.compose(*remove)  # what a killed run left
    try:
        deployment.compose("up", "--no-start")
        deployment.write("old")
        yield deployment
    finally:
        deployment.compose(*remove)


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
    return script


def run_script(script: str, home: Path) -> None:
    """Run a shell script with `home` as the home directory, but for Docker's own settings."""
    docker_config = os.environ.get("DOCKER_CONFIG", str(Path.home() / ".docker"))
    subprocess.run(
        ["bash", "-c", script], check=True, env=os.environ | {"HOME": str(home), "DOCKER_CONFIG": docker_config}
    )


def fail_archiver(monkeypatch: pytest.MonkeyPatch, marker: str) -> None:
    """Make the archiver's script that contains `marker` fail once it has run, as when the disk fills up."""
    run_archiver = cli.run_archiver

    def failing(mounts: Sequence[str], script: str, *args: str, **kwargs: Any) -> bool:
        return run_archiver(mounts, f"{script}\nexit 1" if marker in script else script, *args, **kwargs)

    monkeypatch.setattr(cli, "run_archiver", failing)


def test_restore_brings_back_what_was_backed_up(deployment: Deployment) -> None:
    """Content, owners and modes come back, later files go, and the same containers run again."""
    old, containers = deployment.content(), deployment.containers()
    folder = deployment.backup()
    assert deployment.running() == {"app", "fuseki"}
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
    Path(".env").rename("prod.env")
    result = invoke(["backup", "--env-file", "prod.env", "--output-dir", str(stopped.backups)])
    assert result.exit_code == 0, result.output
    (folder,) = stopped.backups.iterdir()
    assert folder.name.startswith(f"{stopped.project}-")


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


INTERRUPTED = """
from browl import cli
print(cli.run_archiver([], "echo started >&2; sleep 1000; echo done >&2"))
"""
"""Runs a script that Ctrl-C has to stop, printing whether it succeeded."""


def test_ctrl_c_stops_the_archiver(stopped: Deployment) -> None:
    """Ctrl-C stops a script at once, not once its current command has ended, and browl goes on, to clean up."""
    with subprocess.Popen(
        [sys.executable, "-c", INTERRUPTED],
        env=os.environ | {"PYTHONPATH": str(ROOT)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    ) as process:
        assert process.stderr is not None
        assert process.stderr.readline() == "started\n"
        os.killpg(process.pid, signal.SIGINT)
        out, err = process.communicate(timeout=60)  # far less than the sleep
    assert (process.returncode, out) == (0, "False\n"), err
    assert "done" not in err


@pytest.mark.parametrize(("size", "reason"), [(100, "can't be read back"), (0, "is empty")])
def test_a_backup_that_cant_be_read_back_is_a_failure(
    stopped: Deployment, monkeypatch: pytest.MonkeyPatch, size: int, reason: str
) -> None:
    """The archives are checked, so one cut short is reported, though tar succeeded."""
    write_archives = cli.write_archives

    def cut_short(stack: cli.ComposeStack, volumes: dict[str, str], folder: Path) -> bool:
        started = write_archives(stack, volumes, folder)
        os.truncate(folder / "fuseki.tar.gz", size)
        return started

    monkeypatch.setattr(cli, "write_archives", cut_short)
    result = invoke(["backup", "--output-dir", str(stopped.backups)])
    assert result.exit_code == 1, result.output
    assert f"the backup failed, and was removed: fuseki.tar.gz {reason}" in result.stderr
    assert list(stopped.backups.iterdir()) == []


@pytest.mark.parametrize("damage", ["missing", "cut short", "not an archive"])
def test_restore_refuses_a_bad_backup_before_stopping_anything(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    """With an archive missing or damaged, the deployment goes on as it was."""
    folder = deployment.backup()
    deployment.write("new")
    new = deployment.content()
    archive = folder / "fuseki.tar.gz"
    if damage == "missing":
        archive.unlink()
    elif damage == "cut short":
        os.truncate(archive, archive.stat().st_size - 10)
    else:
        archive.write_text("not an archive")
    composed: list[str] = []
    run = cli.ComposeStack.run

    def recorded(self: cli.ComposeStack, *args: str, **kwargs: bool) -> subprocess.CompletedProcess[str]:
        composed.append(args[0])
        return run(self, *args, **kwargs)

    monkeypatch.setattr(cli.ComposeStack, "run", recorded)
    result = invoke(["restore", "--yes", str(folder)])
    assert result.exit_code == 1, result.output
    assert ("isn't a complete backup: it has no fuseki.tar.gz" if damage == "missing" else "damaged") in result.stderr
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
    assert f"the volumes {project}_data and {project}_fuseki of the deployment {project} " in result.stdout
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
def test_make_targets_run_the_commands(argv: list[str], expected: str) -> None:
    """`make backup` and `make restore BACKUP=…` run the `browl` command, or the one `BROWL` names."""
    if shutil.which("make") is None:
        skip_or_fail("no `make`")
    command = ["make", "--silent", *argv, "BROWL=echo BROWL", "HOME=/home/me"]
    result = subprocess.run(command, cwd=ROOT, check=False, capture_output=True, text=True)
    assert (result.returncode, result.stdout) == (0, expected), result.stderr


def test_make_restore_needs_a_folder() -> None:
    """`make restore` alone says how to name the backup."""
    if shutil.which("make") is None:
        skip_or_fail("no `make`")
    result = subprocess.run(["make", "restore", "BROWL=false"], cwd=ROOT, check=False, capture_output=True, text=True)
    assert result.returncode != 0
    assert "usage: make restore BACKUP=" in result.stderr
