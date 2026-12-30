"""Tests for the `browl` command (`browl/cli.py`, #241).

Docker is stubbed, but for the compose files' config and the opt-in demo in real Docker.
"""

import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner, Result

import browl
from browl import cli
from browl.admin import status_json
from browl.enums import JobStage
from browl.jobs import JobState, ServedLoad
from browl.routes import route_path
from tests.conftest import ROOT, free_port
from tests.helpers import served_load
from tests.test_compose import config, environment

DEMO_IMAGE_TAG = "BROWL_TEST_DEMO_IMAGE_TAG"
"""The images' tag for the demo in real Docker (`test_demo_in_docker`), which runs only if it's set."""


def invoke(argv: list[str], input: str | None = None) -> Result:
    """Run the `browl` command with `argv`, and `input` on its stdin, its output captured."""
    return CliRunner().invoke(cli.main, argv, prog_name="browl", input=input)


CLI_MODULES = frozenset({"browl", "browl.cli", "browl.compose_models", "browl.enums", "browl.routes"})
"""The browl modules the command imports: none of the app's, which need its dependencies (#257)."""
PYDANTIC = frozenset({"pydantic", "pydantic_core", "annotated_types", "typing_extensions", "typing_inspection"})
"""Pydantic's package, and those it needs."""


def test_importing_the_cli_imports_none_of_the_app() -> None:
    """The command starts quickly, as it imports only click, Pydantic and the standard library: not FastAPI or numpy.

    Checked in a fresh process, counting only what importing `browl.cli` loads, not what loads at start-up, such as
    coverage under `make test`.
    """
    code = "import json, sys; old = {*sys.modules}; import browl.cli; print(json.dumps(sorted({*sys.modules} - old)))"
    imported = json.loads(subprocess.run([sys.executable, "-c", code], check=True, capture_output=True).stdout)
    assert {name for name in imported if name.split(".")[0] == "browl"} == CLI_MODULES
    others = {name.split(".")[0] for name in imported} - {*sys.stdlib_module_names, "browl"}
    others = {name for name in others if not name.startswith("_sysconfigdata_")}  # the standard library's, per platform
    assert others == {"click", *PYDANTIC}


def test_the_entry_point_is_installed() -> None:
    """The venv's `browl` runs `browl.cli:main`."""
    result = subprocess.run(
        [Path(sys.executable).parent / "browl", "version"], check=True, capture_output=True, text=True
    )
    assert result.stdout == f"{browl.__version__}\n"


class Docker:
    """A stub for the commands `browl.cli` runs, recording them.

    Attributes:
        commands: Each command run, and the variables it added to the environment.
        missing: Whether there's no `docker` command.
        compose_version: What `docker compose version --short` prints; None for a failure, as without Compose.
        engine_version: What `docker info --format {{.ServerVersion}}` prints.
        daemon: Whether `docker info` succeeds.
        demo_port: The port of the demo's app, if it's running.
        up_status: The exit status of `docker compose up`.
        sandbox_log: What the sandbox's log ends with.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Stub Docker for `browl.cli`, with `monkeypatch`."""
        self.commands: list[tuple[list[str], dict[str, str]]] = []
        self.missing = False
        self.compose_version: str | None = "2.26.0\n"
        self.engine_version = "26.0.0\n"
        self.daemon = True
        self.demo_port: int | None = None
        self.up_status = 0
        self.sandbox_log = ""
        monkeypatch.setenv("BROWL_IMAGE_TAG", "0.2.0")  # a source checkout's own images, 0.0.0's, don't exist
        monkeypatch.setattr(cli.shutil, "which", lambda name: None if self.missing else f"/usr/bin/{name}")
        monkeypatch.setattr(cli.subprocess, "run", self.run)

    def run(self, command: list[str], *, env: dict[str, str] | None = None, **_: Any) -> subprocess.CompletedProcess:
        """Record `command`, and return what Docker would."""
        added = {name: value for name, value in (env or {}).items() if os.environ.get(name) != value}
        self.commands.append((command, added))
        out, code = "", 0
        if command[:3] == ["docker", "compose", "version"]:
            out, code = self.compose_version or "", int(self.compose_version is None)
        elif command[:2] == ["docker", "info"]:
            out, code = self.engine_version, int(not self.daemon)
        elif "up" in command:
            code = self.up_status
        elif "--no-log-prefix" in command:
            out = self.sandbox_log
        elif "port" in command:
            out, code = (f"127.0.0.1:{self.demo_port}\n", 0) if self.demo_port else ("", 1)
        return subprocess.CompletedProcess(command, code, out, "Cannot connect to the Docker daemon\n")

    @property
    def compose_runs(self) -> list[tuple[list[str], dict[str, str]]]:
        """The commands run on a stack, not those checking Docker."""
        return [(c, env) for c, env in self.commands if c[2] != "version" and c[:2] != ["docker", "info"]]


@pytest.fixture
def docker(monkeypatch: pytest.MonkeyPatch) -> Docker:
    """Stub Docker for `browl.cli`."""
    return Docker(monkeypatch)


@pytest.fixture
def deployment_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Run in an empty directory, for a deployment."""
    monkeypatch.chdir(tmp_path)
    return tmp_path


def packaged(*args: str) -> list[str]:
    """Return the compose command on the packaged file."""
    return ["-f", str(cli.COMPOSE_FILE), *args]


def test_up_runs_the_packaged_file_with_the_directorys_env(docker: Docker, deployment_dir: Path) -> None:
    """`browl up` runs the packaged file in the current directory, giving its `.env` to Compose and the app."""
    (deployment_dir / ".env").write_text("BASE_URL=http://localhost:8000/\n")
    result = invoke(["up"])
    assert result.exit_code == 0, result.output
    env_file = str(deployment_dir.resolve() / ".env")
    assert docker.compose_runs == [
        (
            [
                "docker",
                "compose",
                "--project-directory",
                str(deployment_dir),
                "--env-file",
                env_file,
                *packaged("up", "--detach", "--wait", "--wait-timeout", str(cli.WAIT_TIMEOUT_S)),
            ],
            {"BROWL_ENV_FILE": env_file},
        )
    ]


def test_env_file_names_the_settings(docker: Docker, deployment_dir: Path) -> None:
    """A relative `--env-file` is made absolute, and wins over the directory's `.env`."""
    (deployment_dir / ".env").touch()
    (deployment_dir / "prod.env").touch()
    result = invoke(["status", "--env-file", "prod.env"])
    assert result.exit_code == 0, result.output
    env_file = str(deployment_dir.resolve() / "prod.env")
    assert docker.compose_runs == [
        (
            ["docker", "compose", "--project-directory", str(deployment_dir), "--env-file", env_file, *packaged("ps")],
            {"BROWL_ENV_FILE": env_file},
        )
    ]


def test_the_directorys_override_file_comes_after_the_packaged_one(docker: Docker, deployment_dir: Path) -> None:
    """The deployment's `docker-compose.override.yml`, such as images pinned by digest, is added."""
    (deployment_dir / "docker-compose.override.yml").touch()
    result = invoke(["status"])
    assert result.exit_code == 0, result.output
    command, _ = docker.compose_runs[0]
    assert command[-5:] == [*packaged(), "-f", str(deployment_dir / "docker-compose.override.yml"), "ps"]


def test_up_needs_settings(docker: Docker, deployment_dir: Path) -> None:
    """Without a `.env`, `browl up` stops before running anything."""
    result = invoke(["up"])
    assert result.exit_code == 1, result.output
    assert f"no .env in {deployment_dir}" in result.stderr
    assert docker.commands == []


def test_a_missing_env_file_is_refused(docker: Docker, deployment_dir: Path) -> None:
    """An `--env-file` that doesn't exist is refused, before Docker is checked."""
    result = invoke(["down", "--env-file", "nowhere.env"])
    assert result.exit_code == 2, result.output
    assert "'nowhere.env' does not exist" in result.stderr
    assert docker.commands == []


@pytest.mark.parametrize(
    ("argv", "compose_args"),
    [
        (["down"], ["down"]),
        (["status"], ["ps"]),
        (["logs"], ["logs"]),
        (["logs", "-f", "--tail", "5", "app"], ["logs", "-f", "--tail", "5", "app"]),
        (["compose", "exec", "app", "ls", "-l", "/data"], ["exec", "app", "ls", "-l", "/data"]),
        (["compose", "pull"], ["pull"]),
        (["logs", "app", "--env-file", "x"], ["logs", "app", "--env-file", "x"]),  # after an argument: Compose's
    ],
)
def test_other_commands_need_no_env(
    docker: Docker, deployment_dir: Path, argv: list[str], compose_args: list[str]
) -> None:
    """Without a `.env`, the commands that don't start anything run without one."""
    result = invoke(argv)
    assert result.exit_code == 0, result.output
    assert docker.compose_runs == [
        (["docker", "compose", "--project-directory", str(deployment_dir), *packaged(*compose_args)], {})
    ]


def test_only_logs_and_compose_pass_options_on(docker: Docker, deployment_dir: Path) -> None:
    """Options browl doesn't know are refused, but for `logs` and `compose`, which pass them on."""
    result = invoke(["down", "-v"])
    assert result.exit_code == 2, result.output
    assert "No such option '-v'" in result.stderr
    assert docker.commands == []


def test_compose_needs_a_command(docker: Docker, deployment_dir: Path) -> None:
    """`browl compose` alone is refused, rather than running Compose's own help."""
    result = invoke(["compose"])
    assert result.exit_code == 2, result.output
    assert "Missing argument 'ARGS...'" in result.stderr
    assert docker.commands == []


def test_composes_exit_status_is_browls(docker: Docker, deployment_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Browl exits with Compose's status."""
    run = docker.run
    monkeypatch.setattr(
        cli.subprocess,
        "run",
        lambda command, **kwargs: run(command, **kwargs) if "ps" not in command else subprocess.CompletedProcess([], 3),
    )
    result = invoke(["status"])
    assert result.exit_code == 3, result.output


@pytest.mark.parametrize("argv", [["-h"], ["demo", "-h"], ["up", "-h"], ["logs", "-h"], ["compose", "-h"]])
def test_h_is_help(docker: Docker, argv: list[str]) -> None:
    """`-h` shows help, as `--help` does, even for the commands that pass other options on to Compose."""
    result = invoke(argv)
    assert result.exit_code == 0, result.output
    assert result.stdout == invoke([*argv[:-1], "--help"]).stdout
    assert result.stdout.startswith(f"Usage: browl {' '.join(argv[:-1])}".rstrip() + " [OPTIONS]")
    assert docker.commands == []


@pytest.mark.parametrize("argv", [["version"], ["--version"]])
def test_version(argv: list[str]) -> None:
    """`browl version`, which the issue asked for, and `browl --version` print browl's version."""
    result = invoke(argv)
    assert result.exit_code == 0, result.output
    assert result.stdout == f"{browl.__version__}\n"


@pytest.mark.parametrize(
    ("setup", "message"),
    [
        ({"missing": True}, "there's no `docker` command: install Docker"),
        ({"compose_version": None}, "browl needs Docker Compose (`docker compose`), which isn't installed"),
        ({"compose_version": "v2.25.9\n"}, "browl needs Docker Compose 2.26.0 or later, not v2.25.9"),
        ({"engine_version": "25.0.5\n"}, "browl needs Docker Engine 26.0.0 or later, not 25.0.5"),
        (
            {"daemon": False},
            (
                "Docker isn't running, or browl can't reach it: start Docker and try again "
                "(Cannot connect to the Docker daemon)"
            ),
        ),
    ],
)
@pytest.mark.parametrize("argv", [["demo"], ["demo", "--down"], ["up"], ["logs"], ["backup"], ["restore", "."]])
def test_missing_docker_is_reported_before_anything_starts(
    docker: Docker,
    deployment_dir: Path,
    setup: dict[str, Any],
    message: str,
    argv: list[str],
) -> None:
    """Each missing piece of Docker is reported, and no Compose command runs."""
    (deployment_dir / ".env").touch()
    for name, value in setup.items():
        setattr(docker, name, value)
    result = invoke(argv)
    assert result.exit_code == 1, result.output
    assert message in result.stderr
    assert docker.compose_runs == []


@pytest.mark.parametrize("argv", [["demo"], ["up"]])
def test_images_must_be_a_releases(
    docker: Docker,
    deployment_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
) -> None:
    """A source checkout's browl, whose packaged file names images tagged 0.0.0, needs `BROWL_IMAGE_TAG` to start."""
    (deployment_dir / ".env").touch()
    monkeypatch.delenv("BROWL_IMAGE_TAG")
    result = invoke(argv)
    assert result.exit_code == 1, result.output
    assert f"this browl, {browl.__version__}, isn't a release, so it has no published images" in result.stderr
    assert docker.commands == []


@pytest.mark.parametrize("argv", [["down"], ["logs"], ["status"], ["compose", "pull"], ["demo", "--down"]])
def test_commands_that_start_nothing_need_no_release(
    docker: Docker, deployment_dir: Path, monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    """Only `up` and `demo` check the images are a release's."""
    monkeypatch.delenv("BROWL_IMAGE_TAG")
    result = invoke(argv)
    assert result.exit_code == 0, result.output
    assert docker.compose_runs


@pytest.mark.parametrize(
    ("dotenv", "ok"),
    [
        ("BROWL_IMAGE_TAG=0.2.0\n", True),
        (" BROWL_IMAGE_TAG = 0.2.0\n", True),
        ("export BROWL_IMAGE_TAG=0.2.0\n", True),
        ('BROWL_IMAGE_TAG="0.2.0"\n', True),
        ("BROWL_IMAGE_TAG='0.2.0'\n", True),
        ("BROWL_IMAGE_TAG=\nBASE_URL=http://localhost:8000/\n", False),
        ("BROWL_IMAGE_TAG=  \nBASE_URL=http://localhost:8000/\n", False),
        ('BROWL_IMAGE_TAG=""\n', False),
        ("BROWL_IMAGE_TAG=''\n", False),
        ("BROWL_IMAGE_TAG= # a comment\n", False),
        ("# BROWL_IMAGE_TAG=0.2.0\n", False),
        ("MY_BROWL_IMAGE_TAG=0.2.0\n", False),
    ],
)
def test_the_images_tag_may_be_in_env(
    docker: Docker, deployment_dir: Path, monkeypatch: pytest.MonkeyPatch, dotenv: str, ok: bool
) -> None:
    """`BROWL_IMAGE_TAG` with a value in the deployment's settings, which Compose reads, will do."""
    (deployment_dir / ".env").write_text(f"BASE_URL=http://localhost:8000/\n{dotenv}")
    monkeypatch.delenv("BROWL_IMAGE_TAG")
    result = invoke(["up"])
    assert result.exit_code == (0 if ok else 1), result.output


@pytest.mark.parametrize(("version", "ok"), [("0.2.0", True), ("0.2.0rc1", True), ("0.2.1.dev3+g1234567", False)])
def test_a_releases_own_images_need_no_tag(
    docker: Docker, demo_steps: "Demo", tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: str, ok: bool
) -> None:
    """An installed release's packaged file names its own images, which are published."""
    packaged_file = tmp_path / "docker-compose.yml"
    text = cli.COMPOSE_FILE.read_text()
    packaged_file.write_text(text.replace("${BROWL_IMAGE_TAG:-0.0.0}", f"${{BROWL_IMAGE_TAG:-{version}}}"))
    monkeypatch.setattr(cli, "COMPOSE_FILE", packaged_file)
    monkeypatch.delenv("BROWL_IMAGE_TAG")
    result = invoke(["demo", "--no-browser"])
    assert result.exit_code == (0 if ok else 1), result.output


@pytest.mark.parametrize(
    "versions",
    [
        {"compose_version": "2.26.0-desktop.1\n"},
        {"compose_version": "v2.26.0\n"},
        {"engine_version": "26.0.0-rc1\n"},  # a pre-release counts as its release
        {"engine_version": "26.1.5+dfsg1\n"},
    ],
)
def test_a_new_enough_docker_passes(docker: Docker, deployment_dir: Path, versions: dict[str, str]) -> None:
    """Versions that distributions and pre-releases print are read, and pass from the minimums on."""
    for name, version in versions.items():
        setattr(docker, name, version)
    result = invoke(["status"])
    assert result.exit_code == 0, result.output
    assert "Warning" not in result.stderr


@pytest.mark.parametrize(
    ("versions", "warning"),
    [
        (
            {"compose_version": "dev\n"},
            "Warning: browl can't read Docker Compose's version, 'dev'; it needs 2.26.0 or later",
        ),
        (
            {"engine_version": "dev\n"},
            "Warning: browl can't read Docker Engine's version, 'dev'; it needs 26.0.0 or later",
        ),
    ],
)
def test_a_version_it_cant_read_is_let_through(
    docker: Docker, deployment_dir: Path, versions: dict[str, str], warning: str
) -> None:
    """A development build's version, say, is warned of, not refused: Compose and the sandbox refuse what they must."""
    for name, version in versions.items():
        setattr(docker, name, version)
    result = invoke(["status"])
    assert result.exit_code == 0, result.output
    assert result.stderr == f"{warning}\n"


def demo_command(*args: str) -> list[str]:
    """Return the compose command on the demo's stack."""
    return ["docker", "compose", "-p", "browl-demo", "-f", str(cli.COMPOSE_FILE), "-f", str(cli.DEMO_FILE), *args]


class Demo:
    """The demo's steps after starting its stack, stubbed and recorded."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Stub the steps, with `monkeypatch`."""
        self.steps: list[tuple[Any, ...]] = []
        self.port_free = True
        monkeypatch.setattr(cli, "port_free", lambda port: self.port_free)
        monkeypatch.setattr(cli, "upload", self.upload)
        monkeypatch.setattr(cli, "wait_for_load", lambda *args: self.steps.append(("wait", *args)))
        monkeypatch.setattr(cli.webbrowser, "open", lambda url: self.steps.append(("open", url)))

    def upload(self, *args: Any) -> int:
        """Record an upload, and return its load's number."""
        self.steps.append(("upload", *args))
        return 7


@pytest.fixture
def demo_steps(monkeypatch: pytest.MonkeyPatch) -> Demo:
    """Stub the demo's steps that need its app."""
    return Demo(monkeypatch)


def test_demo_starts_loads_and_opens(docker: Docker, demo_steps: Demo) -> None:
    """`browl demo` starts its stack, loads the demo ontology with ELK, and opens the browser."""
    result = invoke(["demo"])
    assert result.exit_code == 0, result.output
    port = cli.DEMO_DEFAULT_PORT
    variables = {"BROWL_DEMO_PORT": str(port)}
    assert docker.compose_runs == [
        (demo_command("port", "app", "8000"), variables),
        (demo_command("up", "--detach", "--wait", "--wait-timeout", str(cli.WAIT_TIMEOUT_S)), variables),
    ]
    assert demo_steps.steps == [
        ("upload", port, cli.DEMO_ONTOLOGY, "elk"),
        ("wait", port, 7),
        ("open", f"http://127.0.0.1:{port}/"),
    ]
    assert f"browl's demo is at http://127.0.0.1:{port}/" in result.stdout
    assert f"anyone who can reach port {port} on this computer is an admin" in result.stdout


def test_demo_options(docker: Docker, demo_steps: Demo, tmp_path: Path) -> None:
    """`browl demo` loads the file given, on the port given, with the reasoner given, and opens no browser if told."""
    ontology = tmp_path / "mine.owl"
    ontology.touch()
    result = invoke(["demo", str(ontology), "--port", "9000", "--reasoner", "hermit", "--no-browser"])
    assert result.exit_code == 0, result.output
    assert {env["BROWL_DEMO_PORT"] for _, env in docker.compose_runs} == {"9000"}
    assert demo_steps.steps == [("upload", 9000, ontology, "hermit"), ("wait", 9000, 7)]


def test_demo_down_removes_its_volumes(docker: Docker, demo_steps: Demo) -> None:
    """`browl demo --down` removes the demo's containers and volumes, and loads nothing."""
    result = invoke(["demo", "--down"])
    assert result.exit_code == 0, result.output
    assert docker.compose_runs == [(demo_command("down", "--volumes"), {"BROWL_DEMO_PORT": "8765"})]
    assert demo_steps.steps == []


def test_demo_refuses_a_missing_file(docker: Docker, demo_steps: Demo) -> None:
    """A file that doesn't exist is refused, before Docker is checked."""
    result = invoke(["demo", "nowhere.ttl"])
    assert result.exit_code == 2, result.output
    assert "'nowhere.ttl' does not exist" in result.stderr
    assert docker.commands == []


def test_demo_refuses_a_port_in_use(docker: Docker, demo_steps: Demo) -> None:
    """A port something else holds is refused, before the demo starts."""
    demo_steps.port_free = False
    result = invoke(["demo"])
    assert result.exit_code == 1, result.output
    assert "port 8765 is in use: name another with --port" in result.stderr
    assert all("up" not in command for command, _ in docker.compose_runs)


@pytest.mark.parametrize("port", ["0", "65536", "70000"])
def test_demo_refuses_a_port_out_of_range(docker: Docker, demo_steps: Demo, port: str) -> None:
    """A port that isn't one is refused, before Docker is checked."""
    result = invoke(["demo", "--port", port])
    assert result.exit_code == 2, result.output
    assert "is not in the range 1<=x<=65535" in result.stderr
    assert docker.commands == []


def test_a_running_demo_may_hold_its_port(docker: Docker, demo_steps: Demo) -> None:
    """Running the demo again on its port loads the ontology again."""
    demo_steps.port_free = False
    docker.demo_port = 8765
    result = invoke(["demo", "--no-browser"])
    assert result.exit_code == 0, result.output
    assert [step[0] for step in demo_steps.steps] == ["upload", "wait"]


def test_a_running_demo_keeps_its_port(docker: Docker, demo_steps: Demo) -> None:
    """Running the demo again on another port is refused, so the demo isn't moved to a port it may not get."""
    docker.demo_port = 8765
    result = invoke(["demo", "--port", "9000"])
    assert result.exit_code == 1, result.output
    assert (
        "the demo is running on port 8765: use --port 8765, or remove it first with `browl demo --down`"
        in result.stderr
    )
    assert all("up" not in command for command, _ in docker.compose_runs)
    assert demo_steps.steps == []


@pytest.mark.parametrize(
    "log", ["", "Started\nThe jobs volume, /data/uploads, must be mounted read-only in the sandbox\n"]
)
def test_a_demo_that_doesnt_start_stops_there(docker: Docker, demo_steps: Demo, log: str) -> None:
    """If the stack doesn't start, browl says where to look, with the sandbox's last log line, and uploads nothing."""
    docker.up_status, docker.sandbox_log = 1, log
    result = invoke(["demo"])
    assert result.exit_code == 1, result.output
    assert "the demo didn't start: `docker compose -p browl-demo logs` may say why" in result.stderr
    shown = "The sandbox's last log line: The jobs volume, /data/uploads, must be mounted read-only in the sandbox"
    assert (shown in result.stderr) == bool(log)
    assert demo_steps.steps == []


def test_up_that_fails_shows_the_sandboxs_log(docker: Docker, deployment_dir: Path) -> None:
    """If `up` fails, as when it times out waiting for a sandbox that refuses its mounts, the sandbox's log says why."""
    (deployment_dir / ".env").write_text("BASE_URL=http://localhost:8000/\n")
    docker.up_status, docker.sandbox_log = 1, "SystemExit: the outbox can't be found\n"
    result = invoke(["up"])
    assert result.exit_code == 1, result.output
    assert result.stderr == "The sandbox's last log line: SystemExit: the outbox can't be found\n"
    assert docker.compose_runs[-1][0][-5:] == ["logs", "--no-log-prefix", "--tail", "1", "sandbox"]


def test_interrupting_says_what_keeps_running(
    docker: Docker, demo_steps: Demo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ctrl-C while waiting says the demo is still running."""

    def interrupt(port: int, generation: int) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "wait_for_load", interrupt)
    result = invoke(["demo"])
    assert result.exit_code == 130, result.output
    assert "Stopped waiting; the demo is still running" in result.stderr


def test_port_free() -> None:
    """A port with a listener isn't free; once it's closed, it is."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        port = sock.getsockname()[1]
        assert not cli.port_free(port)
    assert cli.port_free(port)


class App:
    """A stand-in for the demo's app: records uploads, and answers with the responses queued for each path.

    Attributes:
        responses: For each path, the responses still to give, each a status, headers and body, or None to close the
            connection without one; the last repeats.
        uploads: Each upload's headers and body.
    """

    def __init__(self) -> None:
        """Make the server, on a free port; the caller serves it."""
        self.responses: dict[str, list[tuple[int, dict[str, str], str] | None]] = {}
        self.uploads: list[tuple[dict[str, str], bytes]] = []
        app = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                """Answer a poll."""
                self.respond()

            def do_POST(self) -> None:
                """Record an upload, and answer it."""
                body = self.rfile.read(int(self.headers["Content-Length"]))
                app.uploads.append((dict(self.headers), body))
                self.respond()

            def respond(self) -> None:
                """Give the next response queued for the path."""
                queue = app.responses[self.path]
                response = queue.pop(0) if len(queue) > 1 else queue[0]
                if response is None:
                    self.close_connection = True
                    return
                status, headers, body = response
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body.encode())))
                self.end_headers()
                self.wfile.write(body.encode())

            def log_message(self, *args: Any) -> None:
                """Log nothing."""

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch) -> Iterator[App]:
    """Serve a stand-in for the demo's app on a free port; polls don't wait."""
    monkeypatch.setattr(cli, "POLL_S", 0)
    stand_in = App()
    thread = threading.Thread(target=stand_in.server.serve_forever, args=(0.05,), daemon=True)
    thread.start()
    yield stand_in
    stand_in.server.shutdown()
    stand_in.server.server_close()


def test_upload_sends_the_form_the_upload_route_reads(app: App, tmp_path: Path) -> None:
    """The whole file goes, after the reasoner, with a name whose quotes can't end the field."""
    ontology = tmp_path / 'my "pets".ttl'
    ontology.write_bytes(b"@prefix : <https://example.org/> .\n" * 50_000)  # more than one chunk
    app.responses[route_path("upload")] = [
        (HTTPStatus.SEE_OTHER, {"Location": route_path("upload")}, '{"generation": 3}')
    ]
    assert cli.upload(app.port, ontology, "elk") == 3
    [(headers, body)] = app.uploads
    assert headers["Accept"] == "application/json"
    boundary = headers["Content-Type"].removeprefix("multipart/form-data; boundary=")
    head, tail = cli.multipart(boundary, "elk", ontology.name)
    assert body == head + ontology.read_bytes() + tail
    assert b'name="reasoner"\r\n\r\nelk\r\n' in head
    assert head.index(b'name="reasoner"') < head.index(b'name="ontology"')
    assert b'filename="my %22pets%22.ttl"' in head


def test_a_filenames_line_breaks_cant_end_the_header() -> None:
    """A file's name with CR or LF can't add headers or parts to the form."""
    head, _ = cli.multipart("b", "elk", "a\r\nContent-Type: text/html\nb.ttl")
    assert b'filename="a%0D%0AContent-Type: text/html%0Ab.ttl"\r\n' in head


def test_upload_reports_a_refusal_before_the_file_is_sent(tmp_path: Path) -> None:
    """A refusal the app sends before reading the file, then closing the connection, is reported with its reason.

    Sending the rest of the file then fails, but the response is there to read.
    """
    ontology = tmp_path / "big.ttl"
    ontology.write_bytes(b"#" * 64 * 2**20)  # more than the sockets' buffers hold
    body = json.dumps({"detail": "a load job is already running"}).encode()
    response = b"HTTP/1.1 409 Conflict\r\nContent-Type: application/json\r\nConnection: close\r\n"
    response += f"Content-Length: {len(body)}\r\n\r\n".encode() + body
    with socket.create_server(("127.0.0.1", 0)) as server:

        def refuse() -> None:
            connection, _ = server.accept()
            with connection:
                received = b""
                while b"\r\n\r\n" not in received:
                    received += connection.recv(65536)
                connection.sendall(response)
                time.sleep(0.2)  # the response reaches the client before the close resets the connection

        thread = threading.Thread(target=refuse, daemon=True)
        thread.start()
        with pytest.raises(cli.CliError, match=r"^the upload was refused: a load job is already running$"):
            cli.upload(server.getsockname()[1], ontology, "elk")
        thread.join()


def test_upload_reports_the_refusal(app: App) -> None:
    """A refused upload reports the reason the app gives as JSON."""
    app.responses[route_path("upload")] = [
        (HTTPStatus.CONFLICT, {}, json.dumps({"detail": "a load job is already running"}))
    ]
    with pytest.raises(cli.CliError, match=r"^the upload was refused: a load job is already running$"):
        cli.upload(app.port, cli.DEMO_ONTOLOGY, "elk")


@pytest.mark.parametrize("body", ["<html>Bad gateway</html>", "{}", "[]"])
def test_upload_reports_a_status_without_a_reason(app: App, body: str) -> None:
    """A refusal without a reason, such as a proxy's error page, reports the status."""
    app.responses[route_path("upload")] = [(HTTPStatus.BAD_GATEWAY, {}, body)]
    with pytest.raises(cli.CliError, match=r"^the upload was refused \(HTTP 502\)$"):
        cli.upload(app.port, cli.DEMO_ONTOLOGY, "elk")


def test_upload_reports_no_app(tmp_path: Path) -> None:
    """No app at the port is reported, not raised."""
    with pytest.raises(cli.CliError, match=r"^couldn't upload .*pets\.ttl: "):
        cli.upload(free_port(), cli.DEMO_ONTOLOGY, "elk")


@pytest.mark.parametrize("body", ["", "{}"])
def test_upload_reports_an_older_app(app: App, body: str) -> None:
    """An app that accepts the upload without its load's number, as up to 0.3.0, is reported."""
    app.responses[route_path("upload")] = [(HTTPStatus.SEE_OTHER, {"Location": route_path("upload")}, body)]
    with pytest.raises(cli.CliError, match=r"^the demo's images are an older browl's"):
        cli.upload(app.port, cli.DEMO_ONTOLOGY, "elk")


def status_of(job: JobState) -> tuple[int, dict[str, str], str]:
    """Return the app's response with a job state's status, as the status route gives it."""
    return HTTPStatus.OK, {}, json.dumps(status_json(job))


NOW = datetime(2026, 1, 2, tzinfo=UTC)
RUNNING = JobState(generation=2, stage=JobStage.LOADING, started_at=NOW)
"""The load waited for, the second, while the site serves nothing."""
FAILED = replace(RUNNING, finished_at=NOW, failed_stage=JobStage.LOADING, reason="boom")
READY = status_of(replace(RUNNING, stage=JobStage.READY, finished_at=NOW, served=served_load(2)))


@pytest.mark.parametrize("earlier", [None, served_load(1)], ids=["first load", "earlier one served"])
def test_wait_for_load_waits_while_loading(app: App, earlier: ServedLoad | None) -> None:
    """Waiting goes on until the load is served, even if an earlier one is served meanwhile."""
    loading = status_of(replace(RUNNING, served=earlier))
    app.responses[route_path("status")] = [loading, loading, READY]
    cli.wait_for_load(app.port, 2)
    assert app.responses[route_path("status")] == [READY]


@pytest.mark.parametrize(
    ("earlier", "still"),
    [(None, ""), (served_load(1), "; the demo still serves the ontology it had")],
    ids=["first load", "earlier one served"],
)
def test_wait_for_load_reports_a_failure(app: App, earlier: ServedLoad | None, still: str) -> None:
    """A load that failed is reported with its reason and the status page's URL, even if an earlier one is served."""
    app.responses[route_path("status")] = [
        status_of(replace(RUNNING, served=earlier)),
        status_of(replace(FAILED, served=earlier)),
    ]
    url = f"http://127.0.0.1:{app.port}/_browl/admin/status"
    with pytest.raises(cli.CliError, match=f"^{re.escape(f'the load failed: boom{still}: see {url}')}$"):
        cli.wait_for_load(app.port, 2)


def test_wait_for_load_follows_only_its_load(app: App) -> None:
    """Another load started after the one waited for isn't taken for it; its own is ready if it's the one served."""
    newer = replace(RUNNING, generation=3)
    app.responses[route_path("status")] = [status_of(replace(newer, served=served_load(2)))]
    cli.wait_for_load(app.port, 2)
    app.responses[route_path("status")] = [status_of(replace(newer, served=served_load(1)))]
    with pytest.raises(cli.CliError, match=r"^another load has started since: see http"):
        cli.wait_for_load(app.port, 2)


def test_wait_for_load_reports_a_status_it_cant_read(app: App) -> None:
    """An error in place of the status is reported."""
    app.responses[route_path("status")] = [(HTTPStatus.INTERNAL_SERVER_ERROR, {}, "Internal Server Error")]
    with pytest.raises(cli.CliError, match=r"^couldn't read the load's status \(HTTP 500\): see http"):
        cli.wait_for_load(app.port, 2)


def test_wait_for_load_retries_a_dropped_connection(app: App) -> None:
    """A poll the app doesn't answer, e.g. while it restarts, is tried again."""
    app.responses[route_path("status")] = [None, status_of(RUNNING), None, READY]
    cli.wait_for_load(app.port, 2)
    assert app.responses[route_path("status")] == [READY]


def test_wait_for_load_gives_up_on_an_app_that_stays_down(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Once `MAX_UNANSWERED_POLLS` polls in a row go unanswered, waiting stops, saying where to look."""
    monkeypatch.setattr(cli, "MAX_UNANSWERED_POLLS", 3)
    app.responses[route_path("status")] = [None, None, status_of(RUNNING), None, None, None, READY]
    with pytest.raises(
        cli.CliError, match=r"^the demo's app stopped answering: `docker compose -p browl-demo logs app`"
    ):
        cli.wait_for_load(app.port, 2)
    assert app.responses[route_path("status")] == [READY]


DOCKER_STUB = """#!/usr/bin/env bash
case "$*" in
    "compose version --short") echo 2.26.0 ;;
    info*) echo 27.0.0 ;;
    *" logs -f")
        trap 'sleep 0.5; echo stopped; exit 7' INT
        echo following
        while :; do sleep 0.05; done ;;
    *) exit 1 ;;
esac
"""
"""A `docker` that follows logs until Ctrl-C, then takes a while to stop, as Compose's `logs -f` and `up` may."""


def test_ctrl_c_lets_compose_stop(tmp_path: Path) -> None:
    """Ctrl-C goes to Compose, which browl waits for, then exits quietly with Compose's status.

    The terminal sends SIGINT to its foreground process group, here browl's own session.
    """
    (tmp_path / "bin").mkdir()
    docker = tmp_path / "bin" / "docker"
    docker.write_text(DOCKER_STUB)
    docker.chmod(0o755)
    env = os.environ | {"PATH": f"{docker.parent}{os.pathsep}{os.environ['PATH']}"}
    with subprocess.Popen(
        [Path(sys.executable).parent / "browl", "logs", "-f"],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    ) as browl_process:
        assert browl_process.stdout is not None
        assert browl_process.stdout.readline() == "following\n"
        os.killpg(browl_process.pid, signal.SIGINT)
        out, err = browl_process.communicate(timeout=10)
    assert (browl_process.returncode, out, err) == (7, "stopped\n", "")


UNSEEN_ERROR = """
import click
from browl import cli

@click.command()
def fail():
    raise cli.CliError("unseen", 129)

fail()
"""


def test_an_error_that_cant_be_shown_keeps_its_exit_status() -> None:
    """With nothing left to write to, as after SIGHUP: newer Pythons would otherwise exit with 120."""
    reader, writer = os.pipe()
    os.close(reader)
    try:
        command = [sys.executable, "-c", UNSEEN_ERROR]
        result = subprocess.run(command, cwd=ROOT, check=False, stdout=writer, stderr=writer)
    finally:
        os.close(writer)
    assert result.returncode == 129


def test_the_demo_listens_on_localhost_without_a_deployments_settings(compose: None, tmp_path: Path) -> None:
    """Whatever `BROWL_PORT` and the directory's `.env` say."""
    (tmp_path / ".env").write_text("BASE_URL=http://example.org/\nBROWL_PORT=8000\n")
    config_ = config(
        tmp_path, cli.COMPOSE_FILE, cli.DEMO_FILE, name=cli.DEMO_PROJECT, BROWL_PORT="8001", BROWL_DEMO_PORT="9000"
    )
    app = config_["services"]["app"]
    assert config_["name"] == "browl-demo"
    assert [(port["host_ip"], port["published"]) for port in app["ports"]] == [("127.0.0.1", "9000")]
    assert app.get("env_file") is None
    assert app["environment"] == {
        "AUTH_DISABLED": "true",
        "BASE_URL": "http://127.0.0.1:9000/",
        "SANDBOX_SOCKET": "/sandbox/runner.sock",
    }
    assert {volume["name"] for volume in config_["volumes"].values()} == {
        "browl-demo_data",
        "browl-demo_jobs",
        "browl-demo_sandbox",
        "browl-demo_fuseki",
    }


def test_nothing_in_the_demo_restarts_with_docker(compose: None, tmp_path: Path) -> None:
    """The auth-off demo doesn't come back after a reboot, as a deployment does."""
    services = config(tmp_path, cli.COMPOSE_FILE, cli.DEMO_FILE, name=cli.DEMO_PROJECT, BROWL_DEMO_PORT="9000")[
        "services"
    ]
    # Docker's default restart policy is "no".
    assert {name: service.get("restart", "no") for name, service in services.items()} == dict.fromkeys(services, "no")
    services = config(tmp_path, cli.COMPOSE_FILE)["services"]
    assert services.pop("jobs-init").get("restart", "no") == "no"  # it runs once, at `up`
    assert {service["restart"] for service in services.values()} == {"unless-stopped"}


def test_the_demos_port_comes_from_browl(compose: None, tmp_path: Path) -> None:
    """The demo's port has no default in demo.yml: `browl demo` always sets it (`DEMO_DEFAULT_PORT`)."""
    command = ["docker", "compose", "-p", cli.DEMO_PROJECT, "-f", str(cli.COMPOSE_FILE), "-f", str(cli.DEMO_FILE)]
    result = subprocess.run(
        [*command, "config"], cwd=tmp_path, env=environment(), check=False, capture_output=True, text=True
    )
    assert result.returncode != 0
    assert "BROWL_DEMO_PORT is missing a value: browl demo sets it" in result.stderr


def test_browl_env_file_names_the_apps_settings(compose: None, tmp_path: Path) -> None:
    """The app's settings are the project directory's `.env`, unless `BROWL_ENV_FILE` names another file."""
    (tmp_path / ".env").write_text("BASE_URL=http://dot-env.example/\n")
    (tmp_path / "prod.env").write_text("BASE_URL=http://prod.example/\n")
    default = config(tmp_path, cli.COMPOSE_FILE)
    named = config(tmp_path, cli.COMPOSE_FILE, BROWL_ENV_FILE=str(tmp_path / "prod.env"))
    assert default["services"]["app"]["environment"]["BASE_URL"] == "http://dot-env.example/"
    assert named["services"]["app"]["environment"]["BASE_URL"] == "http://prod.example/"


@pytest.mark.demo
def test_demo_in_docker(compose: None) -> None:
    """`browl demo` serves the demo ontology on localhost only, then `browl demo --down` removes it, in real Docker.

    Opt-in, as it pulls the images (`DEMO_IMAGE_TAG`, e.g. a release's version): CI runs the same check on the images it
    builds, in its images job.
    """
    tag = os.environ.get(DEMO_IMAGE_TAG)
    if not tag:
        pytest.skip(f"opt-in: set {DEMO_IMAGE_TAG} to the images' tag, such as a release's version")
    subprocess.run(
        [ROOT / "scripts" / "check-demo.sh", str(free_port()), Path(sys.executable).parent / "browl"],
        env=os.environ | {"BROWL_IMAGE_TAG": tag},
        check=True,
    )
