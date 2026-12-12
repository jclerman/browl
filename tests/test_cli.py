"""Tests for the `browl` command (`browl/cli.py`, #241).

Docker is stubbed, but for the compose files' config and the opt-in demo in real Docker.
"""

import json
import os
import socket
import subprocess
import sys
import threading
from collections.abc import Iterator
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

import browl
from browl import cli
from browl.jobtypes import Reasoner
from tests.conftest import ROOT
from tests.test_compose import environment

DEMO_IMAGE_TAG = "BROWL_TEST_DEMO_IMAGE_TAG"
"""The images' tag for the demo in real Docker (`test_demo_in_docker`), which runs only if it's set."""


def test_importing_the_cli_imports_only_the_standard_library() -> None:
    """The command starts quickly, and imports none of the app (FastAPI, JPype, numpy).

    Checked in a fresh process, counting only what importing `browl.cli` loads, not what loads at start-up, such as
    coverage under `make test`.
    """
    code = "import json, sys; old = {*sys.modules}; import browl.cli; print(json.dumps(sorted({*sys.modules} - old)))"
    imported = json.loads(subprocess.run([sys.executable, "-c", code], check=True, capture_output=True).stdout)
    assert {"browl", "browl.cli"} <= set(imported)
    assert {name for name in imported if name.split(".")[0] not in sys.stdlib_module_names} == {"browl", "browl.cli"}


def test_the_reasoners_are_the_upload_forms() -> None:
    """The demo's `--reasoner` choices are the upload form's, which `browl.cli` can't import."""
    assert tuple(Reasoner) == cli.REASONERS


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
        daemon: Whether `docker info` succeeds.
        demo_running: Whether the demo's app is running.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Stub Docker for `browl.cli`, with `monkeypatch`."""
        self.commands: list[tuple[list[str], dict[str, str]]] = []
        self.missing = False
        self.compose_version: str | None = "2.24.4\n"
        self.daemon = True
        self.demo_running = False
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
            code = int(not self.daemon)
        elif "ps" in command:
            out = "abc123\n" if self.demo_running else ""
        return subprocess.CompletedProcess(command, code, out, "Cannot connect to the Docker daemon\n")

    @property
    def compose_runs(self) -> list[tuple[list[str], dict[str, str]]]:
        """The commands run on a stack, not those checking Docker."""
        return [(c, env) for c, env in self.commands if c[2] not in ("version",) and c[:2] != ["docker", "info"]]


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


def test_up_runs_the_packaged_file_with_the_directorys_env(
    docker: Docker, deployment_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`browl up` runs the packaged file in the current directory, giving its `.env` to Compose and the app."""
    (deployment_dir / ".env").write_text("BASE_URL=http://localhost:8000/\n")
    assert cli.main(["up"]) == 0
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
    assert cli.main(["status", "--env-file", "prod.env"]) == 0
    command, env = docker.compose_runs[0]
    env_file = str(deployment_dir.resolve() / "prod.env")
    assert command[-4:] == ["--env-file", env_file, *packaged("ps")][-4:]
    assert command[command.index("--env-file") + 1] == env_file
    assert env == {"BROWL_ENV_FILE": env_file}


def test_the_directorys_override_file_comes_after_the_packaged_one(docker: Docker, deployment_dir: Path) -> None:
    """The deployment's `docker-compose.override.yml`, such as images pinned by digest, is added."""
    (deployment_dir / "docker-compose.override.yml").touch()
    assert cli.main(["status"]) == 0
    command, _ = docker.compose_runs[0]
    assert command[-5:] == [*packaged(), "-f", str(deployment_dir / "docker-compose.override.yml"), "ps"]


def test_up_needs_settings(docker: Docker, deployment_dir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Without a `.env`, `browl up` stops before running anything."""
    assert cli.main(["up"]) == 1
    assert f"no .env in {deployment_dir}" in capsys.readouterr().err
    assert docker.commands == []


def test_a_missing_env_file_is_refused(
    docker: Docker, deployment_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An `--env-file` that doesn't exist is refused, before Docker is checked."""
    assert cli.main(["down", "--env-file", "nowhere.env"]) == 1
    assert "no settings file 'nowhere.env'" in capsys.readouterr().err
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
    ],
)
def test_other_commands_need_no_env(
    docker: Docker, deployment_dir: Path, argv: list[str], compose_args: list[str]
) -> None:
    """Without a `.env`, the commands that don't start anything run without one."""
    assert cli.main(argv) == 0
    assert docker.compose_runs == [
        (["docker", "compose", "--project-directory", str(deployment_dir), *packaged(*compose_args)], {})
    ]


def test_compose_options_go_only_to_logs(docker: Docker, deployment_dir: Path) -> None:
    """Options browl doesn't know are refused, but for `logs` and `compose`, which pass them on."""
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["down", "-v"])
    assert exit_info.value.code == 2
    assert docker.commands == []


def test_composes_exit_status_is_browls(docker: Docker, deployment_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Browl exits with Compose's status."""
    run = docker.run
    monkeypatch.setattr(
        cli.subprocess,
        "run",
        lambda command, **kwargs: run(command, **kwargs) if "ps" not in command else subprocess.CompletedProcess([], 3),
    )
    assert cli.main(["status"]) == 3


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    """`browl version` prints browl's version."""
    assert cli.main(["version"]) == 0
    assert capsys.readouterr().out == f"{browl.__version__}\n"


@pytest.mark.parametrize(
    ("setup", "message"),
    [
        ({"missing": True}, "there's no `docker` command: install Docker"),
        ({"compose_version": None}, "browl needs Docker Compose (`docker compose`), which isn't installed"),
        ({"compose_version": "v2.24.3\n"}, "browl needs Docker Compose 2.24.4 or later, not v2.24.3"),
        ({"daemon": False}, "Docker isn't running, or browl can't reach it: start Docker and try again"),
    ],
)
@pytest.mark.parametrize("argv", [["demo"], ["demo", "--down"], ["up"], ["logs"]])
def test_missing_docker_is_reported_before_anything_starts(
    docker: Docker,
    deployment_dir: Path,
    capsys: pytest.CaptureFixture[str],
    setup: dict[str, Any],
    message: str,
    argv: list[str],
) -> None:
    """Each missing piece of Docker is reported, and no Compose command runs."""
    (deployment_dir / ".env").touch()
    for name, value in setup.items():
        setattr(docker, name, value)
    assert cli.main(argv) == 1
    assert message in capsys.readouterr().err
    assert docker.compose_runs == []


@pytest.mark.parametrize("argv", [["demo"], ["up"]])
def test_images_must_be_a_releases(
    docker: Docker,
    deployment_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    """A source checkout's browl, whose packaged file names images tagged 0.0.0, needs `BROWL_IMAGE_TAG` to start."""
    (deployment_dir / ".env").touch()
    monkeypatch.delenv("BROWL_IMAGE_TAG")
    assert cli.main(argv) == 1
    assert f"this browl, {browl.__version__}, isn't a release, so it has no published images" in capsys.readouterr().err
    assert docker.commands == []


def test_the_images_tag_may_be_in_env(docker: Docker, deployment_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`BROWL_IMAGE_TAG` in the deployment's settings, which Compose reads, will do."""
    (deployment_dir / ".env").write_text("BASE_URL=http://localhost:8000/\n BROWL_IMAGE_TAG = 0.2.0\n")
    monkeypatch.delenv("BROWL_IMAGE_TAG")
    assert cli.main(["up"]) == 0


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
    assert cli.main(["demo", "--no-browser"]) == (0 if ok else 1)


def test_a_compose_version_it_cant_read_is_let_through(docker: Docker, deployment_dir: Path) -> None:
    """A development build's version, say, isn't refused: Compose itself reports what it can't read."""
    docker.compose_version = "dev\n"
    assert cli.main(["status"]) == 0


def demo_command(port: int, *args: str) -> list[str]:
    """Return the compose command on the demo's stack."""
    return ["docker", "compose", "-p", "browl-demo", "-f", str(cli.COMPOSE_FILE), "-f", str(cli.DEMO_FILE), *args]


class Demo:
    """The demo's steps after starting its stack, stubbed and recorded."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Stub the steps, with `monkeypatch`."""
        self.steps: list[tuple[Any, ...]] = []
        self.port_free = True
        monkeypatch.setattr(cli, "port_free", lambda port: self.port_free)
        monkeypatch.setattr(cli, "upload", lambda *args: self.steps.append(("upload", *args)))
        monkeypatch.setattr(cli, "wait_for_load", lambda port: self.steps.append(("wait", port)))
        monkeypatch.setattr(cli.webbrowser, "open", lambda url: self.steps.append(("open", url)))


@pytest.fixture
def demo_steps(monkeypatch: pytest.MonkeyPatch) -> Demo:
    """Stub the demo's steps that need its app."""
    return Demo(monkeypatch)


def test_demo_starts_loads_and_opens(docker: Docker, demo_steps: Demo, capsys: pytest.CaptureFixture[str]) -> None:
    """`browl demo` starts its stack, loads the demo ontology with ELK, and opens the browser."""
    assert cli.main(["demo"]) == 0
    port = cli.DEMO_PORT
    variables = {"BROWL_DEMO_PORT": str(port)}
    assert docker.compose_runs == [
        (demo_command(port, "ps", "--status", "running", "--quiet", "app"), variables),
        (demo_command(port, "up", "--detach", "--wait", "--wait-timeout", str(cli.WAIT_TIMEOUT_S)), variables),
    ]
    assert demo_steps.steps == [
        ("upload", port, cli.DEMO_ONTOLOGY, "elk"),
        ("wait", port),
        ("open", f"http://127.0.0.1:{port}/"),
    ]
    assert f"browl's demo is at http://127.0.0.1:{port}/" in capsys.readouterr().out


def test_demo_options(docker: Docker, demo_steps: Demo, tmp_path: Path) -> None:
    """`browl demo` loads the file given, on the port given, with the reasoner given, and opens no browser if told."""
    ontology = tmp_path / "mine.owl"
    ontology.touch()
    assert cli.main(["demo", str(ontology), "--port", "9000", "--reasoner", "hermit", "--no-browser"]) == 0
    assert {env["BROWL_DEMO_PORT"] for _, env in docker.compose_runs} == {"9000"}
    assert demo_steps.steps == [("upload", 9000, ontology, "hermit"), ("wait", 9000)]


def test_demo_down_removes_its_volumes(docker: Docker, demo_steps: Demo) -> None:
    """`browl demo --down` removes the demo's containers and volumes, and loads nothing."""
    assert cli.main(["demo", "--down"]) == 0
    assert docker.compose_runs == [(demo_command(cli.DEMO_PORT, "down", "--volumes"), {"BROWL_DEMO_PORT": "8765"})]
    assert demo_steps.steps == []


def test_demo_refuses_a_missing_file(docker: Docker, demo_steps: Demo, capsys: pytest.CaptureFixture[str]) -> None:
    """A file that doesn't exist is refused, before Docker is checked."""
    assert cli.main(["demo", "nowhere.ttl"]) == 1
    assert "no file 'nowhere.ttl'" in capsys.readouterr().err
    assert docker.commands == []


def test_demo_refuses_a_port_in_use(docker: Docker, demo_steps: Demo, capsys: pytest.CaptureFixture[str]) -> None:
    """A port something else holds is refused, before the demo starts."""
    demo_steps.port_free = False
    assert cli.main(["demo"]) == 1
    assert "port 8765 is in use: name another with --port" in capsys.readouterr().err
    assert all("up" not in command for command, _ in docker.compose_runs)


def test_a_running_demo_may_hold_its_port(docker: Docker, demo_steps: Demo) -> None:
    """Running the demo again loads the ontology again."""
    demo_steps.port_free = False
    docker.demo_running = True
    assert cli.main(["demo", "--no-browser"]) == 0
    assert [step[0] for step in demo_steps.steps] == ["upload", "wait"]


def test_a_demo_that_doesnt_start_stops_there(
    docker: Docker, demo_steps: Demo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """If the stack doesn't start, browl says where to look, and uploads nothing."""
    run = docker.run
    monkeypatch.setattr(
        cli.subprocess,
        "run",
        lambda command, **kwargs: subprocess.CompletedProcess([], 1) if "up" in command else run(command, **kwargs),
    )
    assert cli.main(["demo"]) == 1
    assert "the demo didn't start: `docker compose -p browl-demo logs` may say why" in capsys.readouterr().err
    assert demo_steps.steps == []


def test_interrupting_says_what_keeps_running(
    docker: Docker, demo_steps: Demo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Ctrl-C while waiting says the demo is still running."""

    def interrupt(port: int) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "wait_for_load", interrupt)
    assert cli.main(["demo"]) == 130
    assert "anything it started is still running" in capsys.readouterr().err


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
        responses: For each path, the responses still to give, each a status, headers and body; the last repeats.
        uploads: Each upload's headers and body.
    """

    def __init__(self) -> None:
        """Make the server, on a free port; the caller serves it."""
        self.responses: dict[str, list[tuple[int, dict[str, str], str]]] = {}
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
                status, headers, body = queue.pop(0) if len(queue) > 1 else queue[0]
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
    app.responses[cli.UPLOAD_PATH] = [(HTTPStatus.SEE_OTHER, {"Location": cli.UPLOAD_PATH}, "")]
    cli.upload(app.port, ontology, "elk")
    [(headers, body)] = app.uploads
    boundary = headers["Content-Type"].removeprefix("multipart/form-data; boundary=")
    head, tail = cli.multipart(boundary, "elk", ontology.name)
    assert body == head + ontology.read_bytes() + tail
    assert b'name="reasoner"\r\n\r\nelk\r\n' in head
    assert head.index(b'name="reasoner"') < head.index(b'name="ontology"')
    assert b'filename="my %22pets%22.ttl"' in head


def test_upload_reports_the_refusal(app: App) -> None:
    """A refused upload reports the upload page's reason, as text."""
    page = (
        '<p id="upload-error" class="failure" role="alert">The upload was refused: a load job is '
        "&quot;running&quot;</p>"
    )
    app.responses[cli.UPLOAD_PATH] = [(HTTPStatus.CONFLICT, {}, f"<main>{page}</main>")]
    with pytest.raises(cli.CliError, match=r'^The upload was refused: a load job is "running"$'):
        cli.upload(app.port, cli.DEMO_ONTOLOGY, "elk")


def test_upload_reports_a_status_without_a_reason(app: App) -> None:
    """A refusal without the page's reason reports the status."""
    app.responses[cli.UPLOAD_PATH] = [(HTTPStatus.INTERNAL_SERVER_ERROR, {}, "oops")]
    with pytest.raises(cli.CliError, match=r"^HTTP 500$"):
        cli.upload(app.port, cli.DEMO_ONTOLOGY, "elk")


def test_upload_reports_no_app(tmp_path: Path) -> None:
    """No app at the port is reported, not raised."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    with pytest.raises(cli.CliError, match=r"^couldn't upload .*pets\.ttl: "):
        cli.upload(port, cli.DEMO_ONTOLOGY, "elk")


LOADING: tuple[int, dict[str, str], str] = (
    HTTPStatus.SERVICE_UNAVAILABLE,
    {"Retry-After": "2"},
    '{"detail": "The ontology is loading."}',
)
READY: tuple[int, dict[str, str], str] = (HTTPStatus.OK, {}, "{}")


def test_wait_for_load_waits_while_loading(app: App) -> None:
    """Waiting goes on while the API says the ontology is loading (503 with `Retry-After`)."""
    app.responses[cli.ONTOLOGY_PATH] = [LOADING, LOADING, READY]
    cli.wait_for_load(app.port)
    assert app.responses[cli.ONTOLOGY_PATH] == [READY]


def test_wait_for_load_reports_a_failure(app: App) -> None:
    """A 503 without `Retry-After`, a failed load, is reported with the status page's URL."""
    app.responses[cli.ONTOLOGY_PATH] = [LOADING, (HTTPStatus.SERVICE_UNAVAILABLE, {}, "{}")]
    with pytest.raises(cli.CliError, match=rf"^the load failed: see http://127.0.0.1:{app.port}/_browl/admin/status$"):
        cli.wait_for_load(app.port)


def compose_config(*files: Path, project: str | None = None, cwd: Path, **env: str) -> dict[str, Any]:
    """Return the config Compose resolves for `files`, with `env`.

    The project directory is `cwd`, as `browl up` has it, unless `project` is given, as for the demo.
    """
    command = ["docker", "compose", *(["-p", project] if project else ["--project-directory", str(cwd)])]
    for file in files:
        command += ["-f", str(file)]
    result = subprocess.run(
        [*command, "config", "--format", "json"],
        cwd=cwd,
        env=environment(**env),
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(result.stdout)


def test_the_demo_listens_on_localhost_without_a_deployments_settings(compose: None, tmp_path: Path) -> None:
    """Whatever `BROWL_PORT` and the directory's `.env` say."""
    (tmp_path / ".env").write_text("BASE_URL=http://example.org/\nBROWL_PORT=8000\n")
    config = compose_config(
        cli.COMPOSE_FILE,
        cli.DEMO_FILE,
        project=cli.DEMO_PROJECT,
        cwd=tmp_path,
        BROWL_PORT="8001",
        BROWL_DEMO_PORT="9000",
    )
    app = config["services"]["app"]
    assert config["name"] == "browl-demo"
    assert [(port["host_ip"], port["published"]) for port in app["ports"]] == [("127.0.0.1", "9000")]
    assert app.get("env_file") is None
    assert app["environment"] == {
        "AUTH_DISABLED": "true",
        "BASE_URL": "http://127.0.0.1:9000/",
        "SANDBOX_SOCKET": "/sandbox/runner.sock",
    }
    assert {volume["name"] for volume in config["volumes"].values()} == {
        "browl-demo_data",
        "browl-demo_jobs",
        "browl-demo_sandbox",
        "browl-demo_fuseki",
    }


def test_browl_env_file_names_the_apps_settings(compose: None, tmp_path: Path) -> None:
    """The app's settings are the project directory's `.env`, unless `BROWL_ENV_FILE` names another file."""
    (tmp_path / ".env").write_text("BASE_URL=http://dot-env.example/\n")
    (tmp_path / "prod.env").write_text("BASE_URL=http://prod.example/\n")
    default = compose_config(cli.COMPOSE_FILE, cwd=tmp_path)
    named = compose_config(cli.COMPOSE_FILE, cwd=tmp_path, BROWL_ENV_FILE=str(tmp_path / "prod.env"))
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
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    subprocess.run(
        [ROOT / "scripts" / "check-demo.sh", str(port), Path(sys.executable).parent / "browl"],
        env=os.environ | {"BROWL_IMAGE_TAG": tag},
        check=True,
    )
