"""The `browl` command: run browl's published images with Docker Compose (#241).

browl needs Java, ROBOT, Jena, Fuseki and the sandbox, so the command runs the compose file packaged with browl
(`browl/deploy/docker-compose.yml`) rather than browl itself: a deployment in the current directory, or a demo of its
own. It imports only click, Pydantic, the standard library and browl's modules that use only those
(`browl.compose_models`, `browl.enums`, `browl.routes`), so it starts quickly (`tests/test_cli.py`).
"""

import csv
import gzip
import http.client
import io
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import uuid
import webbrowser
import zlib
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import IO, Any

import click
from pydantic import ValidationError

import browl
from browl.compose_models import (
    SERVICE_LABEL,
    ComposeConfig,
    Container,
    ServiceState,
    service_state,
)
from browl.enums import Reasoner
from browl.routes import route_path

DEPLOY = Path(__file__).parent / "deploy"
COMPOSE_FILE = DEPLOY / "docker-compose.yml"
"""The packaged compose file, which runs the published images of browl's version."""
DEMO_FILE = DEPLOY / "demo.yml"
"""The demo's changes to the compose file. It leaves `RESERVED_PREFIX` at its default, which `browl.routes` assumes."""
DEMO_ONTOLOGY = DEPLOY / "pets.ttl"
"""The ontology `browl demo` loads unless given one; the manual's screenshots show it too."""
DEMO_PROJECT = "browl-demo"
"""The demo's Compose project, so its containers and volumes are apart from a deployment's (`browl`)."""
DEMO_DEFAULT_PORT = 8765
"""The demo's default port on localhost: not 8000, a deployment's default, so both can run."""
ENV_FILE = ".env"
"""A deployment's settings file, in the current directory unless `--env-file` names another."""
OVERRIDE_FILE = "docker-compose.override.yml"
"""A deployment's own changes to the packaged file, such as images pinned by digest, if its directory has one. Compose
reads a file of this name by itself only without `-f`, so browl adds it."""

MIN_COMPOSE: tuple[int, int, int] = (2, 26, 0)
"""The oldest Compose that runs the compose files: `env_file`'s `required` needs 2.24.0, `!override` 2.24.4, and the
sandbox's `volume.subpath` mount 2.26.0 (P-64)."""
MIN_ENGINE: tuple[int, int, int] = (26, 0, 0)
"""The oldest Docker Engine that runs the compose files: the first with volume subpath mounts (DESIGN.md §2.4, "The
sandbox")."""
WAIT_TIMEOUT_S: int = 300
"""How long `up` waits for the services to be healthy, once their images are pulled; and `backup` and `restore`, once
they've started them."""
MIN_ANSWER_S = 5.0
"""How long `wait_until_healthy` gives Docker to answer, at least, however little of its time is left."""
POLL_S = 1.0
"""How often `browl demo` checks whether the load has finished, and `wait_until_healthy` the services."""
HTTP_TIMEOUT_S = 30
"""How long `browl demo` waits for each response from the app."""
MAX_UNANSWERED_POLLS = 60
"""How many polls in a row the app may leave unanswered, e.g. while it restarts, before `browl demo` gives up."""

JOBS_VOLUME = "jobs"
"""The volume of the latest load's files, which the site offers for download."""
BACKUP_VOLUMES = ("data", "fuseki", JOBS_VOLUME)
"""The compose file's volumes that a backup holds, each as `archive_name`; `sandbox` needs none. One made with the
operator manual's script up to 0.3.0 lacks `JOBS_VOLUME`."""
BACKUPS = Path("~/browl-backups")
"""The directory `browl backup` puts each backup's folder in, unless `--output-dir` names another."""
PARTIAL_SUFFIX = ".partial"
"""Ends the name of a backup's folder until the backup is complete."""
ARCHIVER_IMAGE = "debian:trixie-slim"
"""The image whose tar and gzip write, check and unpack a backup's archives."""
ARCHIVER_NAME = "browl-archiver"
"""Begins the names of `ARCHIVER_IMAGE`'s containers."""

RELEASE = re.compile(r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)((a|b|rc)(0|[1-9]\d*))?")
"""A release's version, whose images are published: scripts/tag-grammar.sh's grammar (tests/test_release.py)."""
IMAGE_TAG = re.compile(r"\$\{BROWL_IMAGE_TAG:-([^}]*)\}")
"""The packaged file's image tags, whose default is the version browl was built with."""
PLACEHOLDER = "0.0.0"
"""The packaged file's version in a source checkout, which building browl replaces (pyproject.toml)."""
IMAGE_TAG_SETTING = re.compile(
    r"""^[ \t]*(export[ \t]+)?BROWL_IMAGE_TAG[ \t]*=[ \t]*([^\s"'#]|"[^"\s]|'[^'\s])""", re.MULTILINE
)
"""A settings file's `BROWL_IMAGE_TAG`, for Compose, with a value: unquoted, or in quotes."""

GET_DOCKER = "https://docs.docker.com/get-started/get-docker/"
HOW_TO_START = "start them with `browl up`, or `make up` in a clone, and if that fails, see `browl logs`"
"""What to do about a deployment's services that didn't start."""
OPERATOR_MANUAL = "https://github.com/jclerman/browl/blob/main/docs/manual/operator.md"


class CliError(click.ClickException):
    """A problem to report in a line, with no traceback; the command exits with `exit_code`."""

    def __init__(self, message: str, exit_code: int = 1) -> None:
        """Make the error."""
        super().__init__(message)
        self.exit_code = exit_code  # type: ignore[misc]  # click types it as the class's, but reads the error's own

    def show(self, file: IO[Any] | None = None) -> None:
        """Show the message, if the terminal is still there: after SIGHUP, it isn't.

        Newer Pythons keep what they couldn't write, try again as they exit, and then exit with 120, not `exit_code`.
        So that goes to the null device.
        """
        with suppress(OSError):
            super().show(file)
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.flush()
            except OSError:
                with open(os.devnull, "wb") as null:
                    os.dup2(null.fileno(), stream.fileno())


class Termination:
    """SIGTERM, and SIGHUP on systems that have it, as errors, so that a command cleans up before it ends.

    A signal raises only within `raised`, around a long step, and otherwise at the next such step or `check`. So it
    can't break into stopping or starting the services, or into a cleanup. Only the first one raises.

    Attributes:
        count: How many signals have come.
    """

    def __init__(self) -> None:
        """Start with no signal received."""
        self.count = 0
        self._first: int | None = None
        self._raising = False

    @contextmanager
    def handled(self) -> Iterator[None]:
        """Handle the signals meanwhile, except one that's ignored, as `nohup` has SIGHUP."""
        self.count, self._first, self._raising = 0, None, False
        signals = [getattr(signal, name) for name in ("SIGTERM", "SIGHUP") if hasattr(signal, name)]
        previous = {
            signum: signal.signal(signum, self._receive)
            for signum in signals
            if signal.getsignal(signum) != signal.SIG_IGN
        }
        try:
            yield
        finally:
            for signum, handler in previous.items():
                signal.signal(signum, handler)

    def error(self) -> CliError | None:
        """Return the error for the first signal received, if any, with a shell's exit status for it."""
        if self._first is None:
            return None
        return CliError(f"stopped by {signal.Signals(self._first).name}", 128 + self._first)

    def check(self) -> None:
        """Raise the error for the first signal received, if any."""
        if error := self.error():
            raise error

    @contextmanager
    def raised(self) -> Iterator[None]:
        """Let a signal interrupt what runs meanwhile, or if one has come already, don't run it."""
        self._raising = True
        try:
            self.check()
            yield
        finally:
            self._raising = False

    def _receive(self, signum: int, frame: object) -> None:
        """Note a signal, and raise its error if it's the first, within `raised`."""
        self.count += 1
        if self._first is None:
            self._first = signum
            if self._raising:
                self.check()


TERMINATION = Termination()
"""The signals received by `browl backup` or `browl restore`."""


@contextmanager
def ctrl_c_left_to_the_child() -> Iterator[list[int]]:
    """Leave Ctrl-C to the command run meanwhile, which gets it from the terminal too, so it can stop what it started.

    browl then goes on once that command has exited. Yields a list that gets an item at each Ctrl-C.
    """
    pressed: list[int] = []
    # The child has the default handler.
    interrupt = signal.signal(signal.SIGINT, lambda signum, frame: pressed.append(signum))
    try:
        yield pressed
    finally:
        signal.signal(signal.SIGINT, interrupt)


@dataclass(frozen=True)
class ComposeStack:
    """A Compose project that runs the packaged compose file: a deployment, or the demo.

    Attributes:
        options: Compose's options before its command: the project and its files.
        variables: Variables for the compose files, added to this process's environment.
    """

    options: tuple[str, ...]
    variables: Mapping[str, str] = field(default_factory=dict)

    def command(self, *args: str) -> list[str]:
        """Return the `docker compose` command that runs Compose's command `args` on this project."""
        return ["docker", "compose", *self.options, *args]

    def run(self, *args: str, capture: bool = False, check: bool = False) -> subprocess.CompletedProcess[str]:
        """Run Compose's command `args` on this project, its output captured if `capture`, else shown.

        Ctrl-C goes to Compose, from the terminal, and browl waits for it, so Compose can stop what it started.

        Raises:
            click.exceptions.Exit: With Compose's exit status, if it failed and `check`.
        """
        with ctrl_c_left_to_the_child():
            result = subprocess.run(
                self.command(*args),
                env=os.environ | dict(self.variables),
                check=False,
                capture_output=capture,
                text=True,
            )
        if check and result.returncode:
            raise click.exceptions.Exit(result.returncode)
        return result


def deployment(env_file: Path | None) -> tuple[ComposeStack, Path | None]:
    """Return the deployment in the current directory, and its settings file: `env_file`, else its `.env`, if any.

    Compose reads the file for the compose file's variables (`--env-file`), and the app for its settings
    (`BROWL_ENV_FILE`). The directory's `OVERRIDE_FILE`, if any, comes after the packaged file.
    """
    options = ["--project-directory", str(Path.cwd())]
    variables = {}
    if env_file is None and (Path.cwd() / ENV_FILE).is_file():
        env_file = Path(ENV_FILE)
    if env_file is not None:
        env_file = env_file.resolve()
        options += ["--env-file", str(env_file)]
        variables["BROWL_ENV_FILE"] = str(env_file)
    options += ["-f", str(COMPOSE_FILE)]
    if (override := Path.cwd() / OVERRIDE_FILE).is_file():
        options += ["-f", str(override)]
    return ComposeStack(tuple(options), variables), env_file


def demo_stack(port: int) -> ComposeStack:
    """Return the demo's stack, its app on `port` on localhost."""
    return ComposeStack(
        ("-p", DEMO_PROJECT, "-f", str(COMPOSE_FILE), "-f", str(DEMO_FILE)), {"BROWL_DEMO_PORT": str(port)}
    )


def docker_version(text: str) -> tuple[int, ...] | None:
    r"""Return the version `docker compose version --short`, or the engine's from `docker info`, printed; else None.

    Examples:
        >>> docker_version("v2.24.4\n"), docker_version("5.7.0"), docker_version("dev")
        ((2, 24, 4), (5, 7, 0), None)
        >>> docker_version("26.1.5+dfsg1\n"), docker_version("26.0.0-rc1"), docker_version("2.26.0-desktop.1")
        ((26, 1, 5), (26, 0, 0), (2, 26, 0))
    """
    match = re.match(r"v?(\d+)\.(\d+)\.(\d+)", text.strip())
    return None if match is None else tuple(int(part) for part in match.groups())


def _check_version(name: str, printed: str, minimum: tuple[int, int, int]) -> None:
    """Check that the version of Docker's `name` that it `printed` is at least `minimum`; warn if it's unreadable.

    A pre-release counts as its release. A version that isn't read, such as a development build's or another engine's,
    is let through with a warning: Compose refuses what it can't run, and the sandbox what it can't trust.

    Raises:
        CliError: It's older.
    """
    version, wanted = docker_version(printed), ".".join(map(str, minimum))
    if version is None:
        click.echo(
            f"Warning: browl can't read {name}'s version, {printed.strip()!r}; it needs {wanted} or later", err=True
        )
    elif version < minimum:
        raise CliError(f"browl needs {name} {wanted} or later, not {printed.strip()}")


def _run(command: Sequence[str], deadline: float | None = None) -> subprocess.CompletedProcess[str]:
    """Run Docker's `command`, which only reads, its output captured.

    Raises:
        CliError: It hadn't ended by the `deadline`, if given, a time of `time.monotonic`, or within `MIN_ANSWER_S`, if
            that's later.
    """
    timeout = None if deadline is None else max(deadline - time.monotonic(), MIN_ANSWER_S)
    try:
        return subprocess.run(command, check=False, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise CliError(f"`{' '.join(command[:2])}` didn't answer in time") from None


def check_docker() -> None:
    """Check that Docker, Compose and Docker's daemon are there, before anything starts.

    Raises:
        CliError: One is missing, or Compose or the engine is too old.
    """
    if shutil.which("docker") is None:
        raise CliError(f"browl runs in Docker, but there's no `docker` command: install Docker ({GET_DOCKER})")
    result = _run(["docker", "compose", "version", "--short"])
    if result.returncode:
        raise CliError(f"browl needs Docker Compose (`docker compose`), which isn't installed ({GET_DOCKER})")
    _check_version("Docker Compose", result.stdout, MIN_COMPOSE)
    result = _run(["docker", "info", "--format", "{{.ServerVersion}}"])
    if result.returncode:
        reason = (result.stderr.strip().splitlines() or ["no reason given"])[-1]
        raise CliError(f"Docker isn't running, or browl can't reach it: start Docker and try again ({reason})")
    _check_version("Docker Engine", result.stdout, MIN_ENGINE)


def check_images(env_file: Path | None = None) -> None:
    """Check that the images to run are a release's, so they're published, before anything starts.

    They're `BROWL_IMAGE_TAG`'s, from the environment or `env_file`, else browl's own version, which isn't a release's
    in a source checkout (0.0.0) or a build between releases.

    Raises:
        CliError: They're browl's own version, and that isn't a release's.
    """
    if os.environ.get("BROWL_IMAGE_TAG") or (env_file and IMAGE_TAG_SETTING.search(env_file.read_text())):
        return
    match = IMAGE_TAG.search(COMPOSE_FILE.read_text())
    if match is None or match.group(1) == PLACEHOLDER or not RELEASE.fullmatch(match.group(1)):
        raise CliError(
            f"this browl, {browl.__version__}, isn't a release, so it has no published images: "
            "set BROWL_IMAGE_TAG to a release's version, such as 0.2.0"
        )


def port_free(port: int) -> bool:
    """Return whether `port` on localhost is free for the demo to listen on."""
    with socket.socket() as sock:
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def demo_port(stack: ComposeStack) -> int | None:
    """Return the port on localhost of the demo's app, if it's running."""
    result = stack.run("port", "app", "8000", capture=True)
    port = result.stdout.strip().rpartition(":")[2]
    return int(port) if result.returncode == 0 and port.isdigit() else None


def multipart(boundary: str, reasoner: str, filename: str) -> tuple[bytes, bytes]:
    """Return the upload form's body before the file's content, and after it.

    The reasoner comes before the file, as the upload route requires (DESIGN.md §2.13).
    """
    name = filename.translate({ord('"'): "%22", ord("\r"): "%0D", ord("\n"): "%0A"})
    head = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="reasoner"\r\n\r\n'
        f"{reasoner}\r\n"
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="ontology"; filename="{name}"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
    )
    return head.encode(), f"\r\n--{boundary}--\r\n".encode()


def upload(port: int, ontology: Path, reasoner: str) -> int:
    """Upload `ontology` to the demo's app, streamed from the file, to load with `reasoner`; return the load's number.

    It asks for JSON, for that number or a refusal's reason (`browl.admin.upload`).

    Raises:
        CliError: The app refused it, couldn't be reached, or is an older browl's, which doesn't give the number.
    """
    boundary = uuid.uuid4().hex
    head, tail = multipart(boundary, reasoner, ontology.name)
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=HTTP_TIMEOUT_S)
    try:
        connection.putrequest("POST", route_path("upload"))
        connection.putheader("Accept", "application/json")
        connection.putheader("Content-Type", f"multipart/form-data; boundary={boundary}")
        connection.putheader("Content-Length", str(len(head) + ontology.stat().st_size + len(tail)))
        connection.endheaders()
        try:
            connection.send(head)
            with ontology.open("rb") as file:
                while chunk := file.read(2**20):
                    connection.send(chunk)
            connection.send(tail)
        except OSError:
            pass  # the app refused the upload before reading it all: its response says why
        response = connection.getresponse()
        body = response.read()
    except (OSError, http.client.HTTPException) as error:
        raise CliError(f"couldn't upload {ontology}: {error}") from error
    finally:
        connection.close()
    if response.status != http.client.SEE_OTHER:
        try:
            reason = f"the upload was refused: {json.loads(body)['detail']}"
        except (ValueError, KeyError, TypeError):
            reason = f"the upload was refused (HTTP {response.status})"
        raise CliError(reason)
    try:
        return int(json.loads(body)["generation"])
    except (ValueError, KeyError, TypeError) as error:
        raise CliError(
            "the demo's images are an older browl's, whose load this command can't follow: "
            "set BROWL_IMAGE_TAG to a newer release's version, or install the images' own version of browl"
        ) from error


def wait_for_load(port: int, generation: int) -> None:
    """Wait until the demo's app serves the load `generation`, polling the load status (`browl.admin.status_json`).

    That the site serves an ontology doesn't say so, as it goes on serving an earlier load's meanwhile, and if this
    one fails.

    Raises:
        CliError: The load failed, another replaced it, its status can't be read, or the app stopped answering
            (`MAX_UNANSWERED_POLLS`).
    """
    see = f"see http://127.0.0.1:{port}{route_path('status')}"
    unanswered = 0
    while True:
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=HTTP_TIMEOUT_S)
        try:
            connection.request("GET", route_path("status"), headers={"Accept": "application/json"})
            response = connection.getresponse()
            body = response.read()
        except (OSError, http.client.HTTPException) as error:  # e.g. the app restarting
            unanswered += 1
            if unanswered >= MAX_UNANSWERED_POLLS:
                raise CliError(
                    f"the demo's app stopped answering: `docker compose -p {DEMO_PROJECT} logs app` may say why"
                ) from error
        else:
            unanswered = 0
            if response.status != http.client.OK:
                raise CliError(f"couldn't read the load's status (HTTP {response.status}): {see}")
            job = json.loads(body)
            if job["served_generation"] == generation:
                return
            if job["generation"] != generation:
                raise CliError(f"another load has started since: {see}")
            if not job["running"]:
                still = "" if job["served_generation"] is None else "; the demo still serves the ontology it had"
                raise CliError(f"the load failed: {job['reason']}{still}: {see}")
        finally:
            connection.close()
        time.sleep(POLL_S)


def run_deployment(env_file: Path | None, *args: str, up: bool = False) -> None:
    """Run Compose's command `args` on the deployment in the current directory; `up` checks it can start first.

    Raises:
        CliError: For `up`, there's no settings file.
        click.exceptions.Exit: With Compose's exit status, if it failed.
    """
    stack, settings = deployment(env_file)
    if up:
        if settings is None:
            raise CliError(
                f"no {ENV_FILE} in {Path.cwd()}: write one as {OPERATOR_MANUAL}#using-the-published-images says, "
                "or name one with --env-file"
            )
        check_images(settings)
    check_docker()
    result = stack.run(*args)
    if result.returncode:
        if up:
            show_sandbox_log(stack)
        raise click.exceptions.Exit(result.returncode)


def show_sandbox_log(stack: ComposeStack) -> None:
    """Show the sandbox's last log line, if any: a runner that refuses its mounts says why there, and is restarted.

    `up --wait` would otherwise report only that it timed out.
    """
    result = stack.run("logs", "--no-log-prefix", "--tail", "1", "sandbox", capture=True)
    if result.returncode == 0 and (lines := result.stdout.strip().splitlines()):
        click.echo(f"The sandbox's last log line: {lines[-1]}", err=True)


def archive_name(volume: str) -> str:
    """Return the name of `volume`'s archive in a backup's folder, which the operator manual's scripts use too."""
    return f"{volume}.tar.gz"


def compose_output(stack: ComposeStack, *args: str) -> str:
    """Return what Compose's command `args` prints for `stack`.

    Raises:
        CliError: It failed.
    """
    result = stack.run(*args, capture=True)
    if result.returncode:
        raise TERMINATION.error() or CliError(f"`docker compose {args[0]}` failed: {result.stderr.strip()}")
    return result.stdout


def unreadable(command: str, error: ValidationError) -> CliError:
    """Return the error to report when what `command` printed isn't what browl expects, by Pydantic's `error`.

    It says where, but doesn't quote what's there, as a deployment's config holds its secrets.
    """
    first = error.errors(include_url=False, include_context=False, include_input=False)[0]
    where = ".".join(map(str, first["loc"]))
    return CliError(f"browl can't read what `{command}` printed: {where + ': ' if where else ''}{first['msg']}")


def compose_config(stack: ComposeStack) -> ComposeConfig:
    """Return the config Compose resolves for `stack`.

    Raises:
        CliError: Compose failed, or its config isn't what browl expects.
    """
    printed = compose_output(stack, "config", "--format", "json")
    try:
        return ComposeConfig.model_validate_json(printed)
    except ValidationError as error:
        raise unreadable("docker compose config", error) from None


def backed_up_volumes(config: ComposeConfig) -> dict[str, str]:
    """Return Docker's name for each of `BACKUP_VOLUMES`, by a deployment's `config`.

    Raises:
        CliError: The deployment uses no such volume, or it doesn't exist, so there's no such deployment here. Docker
            would create it, empty.
    """
    project = config.name
    if unused := [volume for volume in BACKUP_VOLUMES if volume not in config.volumes]:
        raise CliError(
            f"the deployment {project} doesn't use the volume {' or '.join(unused)}, as when {OVERRIDE_FILE} puts a "
            "host directory in its place: browl backs up and restores only Docker volumes"
        )
    volumes = {volume: config.volumes[volume].name for volume in BACKUP_VOLUMES}
    missing = [name for name in volumes.values() if _run(["docker", "volume", "inspect", name]).returncode]
    if missing:
        raise CliError(
            f"the deployment {project} has no volume {' or '.join(missing)}: run browl in the deployment's directory, "
            "or to restore to a new host, first create the deployment without starting it "
            "(`browl compose up --no-start`)"
        )
    return volumes


def service_containers(config: ComposeConfig, deadline: float | None = None) -> dict[str, str]:
    """Return the service of each of a deployment's containers, running or not, by the container's ID.

    Those of `docker compose run` aren't a service's own, though they have its label, so they're left out.

    Raises:
        CliError: Docker couldn't list them, or not by the `deadline` (`_run`).
    """
    labels = (f"com.docker.compose.project={config.name}", "com.docker.compose.oneoff=False")
    filters = [arg for label in labels for arg in ("--filter", f"label={label}")]
    template = f'{{{{.ID}}}} {{{{.Label "{SERVICE_LABEL}"}}}}'
    result = _run(["docker", "ps", "--all", *filters, "--format", template], deadline)
    if result.returncode:
        raise CliError(f"couldn't list the deployment's containers: {result.stderr.strip()}")
    return dict(line.split(" ", 1) for line in result.stdout.splitlines())


def created_services(config: ComposeConfig) -> list[str]:
    """Return the services of a deployment's `config` that have a container, running or not.

    Raises:
        CliError: Docker couldn't list them.
    """
    created = set(service_containers(config).values())
    return [service for service in config.services if service in created]


def check_startable(config: ComposeConfig, services: Sequence[str], created: Sequence[str]) -> None:
    """Check that all that Compose needs to start `services` again are `created`, before they're stopped.

    `jobs-init`, which has always exited, goes with `docker container prune`, and `start` creates no containers.

    Raises:
        CliError: A service they depend on has no container.
    """
    needed, found = list(services), set(services)
    for service in needed:  # grows meanwhile
        dependencies = config.services[service].depends_on if service in config.services else {}
        new = {name for name, dependency in dependencies.items() if dependency.required} - found
        needed += sorted(new)
        found |= new
    if missing := [service for service in needed if service not in created and service not in services]:
        raise CliError(
            f"nothing was stopped, as the services couldn't be started again: {' and '.join(missing)} has no "
            "container, as after `docker container prune`. Create it with `browl up`, or `make up` in a clone; for a "
            "deployment that's stopped, with `browl compose up --no-start`, or `docker compose up --no-start` in a "
            "clone. Then try again"
        )


def running_services(stack: ComposeStack) -> list[str]:
    """Return the services of `stack` that are running, or that Docker keeps restarting."""
    return compose_output(stack, "ps", "--services", "--status", "running", "--status", "restarting").split()


def pull_archiver() -> None:
    """Pull `ARCHIVER_IMAGE` unless it's there, so a failed download doesn't come after the services have stopped.

    Raises:
        CliError: It couldn't be pulled.
    """
    if _run(["docker", "image", "inspect", ARCHIVER_IMAGE]).returncode:
        with ctrl_c_left_to_the_child(), TERMINATION.raised():
            failed = subprocess.run(["docker", "pull", "--quiet", ARCHIVER_IMAGE], check=False).returncode
        if failed:
            raise CliError(f"couldn't pull {ARCHIVER_IMAGE}, whose tar makes and unpacks the backups")


def mount(kind: str, source: str, target: str, *options: str) -> str:
    """Return a mount for Docker's `--mount`, which reads it as a line of CSV.

    Examples:
        >>> mount("bind", "/a, b", "/backup", "readonly")
        'type=bind,"src=/a, b",dst=/backup,readonly'
    """
    line = io.StringIO()
    csv.writer(line, lineterminator="").writerow([f"type={kind}", f"src={source}", f"dst={target}", *options])
    return line.getvalue()


def run_archiver(mounts: Sequence[str], script: str, *args: str, output: Path | None = None) -> bool:
    """Run the shell `script` with `args` in a container of `ARCHIVER_IMAGE`, and return whether it succeeded.

    However it ends, the container has stopped by then.

    Args:
        mounts: The container's mounts (`mount`).
        script: The script, for `sh -e`.
        args: The script's arguments, `$1` on.
        output: A file to create for the script's output, readable only by the user; if None, the output is shown.

    Raises:
        CliError: A signal has ended browl (`TERMINATION`).
    """
    name = f"{ARCHIVER_NAME}-{uuid.uuid4().hex}"
    create = ["docker", "create", "--name", name, "--rm", "--init", "--network", "none"]
    # Docker would keep the output, which may be the backup, in the container's log too.
    create += ["--log-driver", "none"]
    # So Ctrl-C stops the script's current command, such as tar, too: the shell alone would wait for its end.
    create += ["--env", "TINI_KILL_PROCESS_GROUP=1"]
    for item in mounts:
        create += ["--mount", item]
    create += [ARCHIVER_IMAGE, "sh", "-ec", script, "sh", *args]
    with ctrl_c_left_to_the_child() as pressed:
        try:
            # Not `docker run`: killed at the wrong time, it leaves a container that's still being created, and so isn't
            # there to remove yet. In a session of its own, this gets none of the terminal's signals.
            created = subprocess.run(create, check=False, stdout=subprocess.DEVNULL, start_new_session=True)
            if created.returncode or pressed:
                return False
            with TERMINATION.raised(), nullcontext() if output is None else private_file(output) as file:
                ran = subprocess.run(["docker", "start", "--attach", name], check=False, stdout=file)
            return ran.returncode == 0 and not pressed
        finally:
            subprocess.run(["docker", "rm", "--force", name], check=False, capture_output=True, start_new_session=True)


def private_file(path: Path) -> IO[bytes]:
    """Create the file `path`, readable only by the user, and return it, open for writing."""
    return open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb")


def backup_mount(folder: Path) -> str:
    """Return the read-only mount of a backup's `folder`, at /backup."""
    return mount("bind", str(folder), "/backup", "readonly")


def check_archives(folder: Path) -> list[str]:
    """Check that the backup in `folder` can be restored, and return the volumes whose archives it has.

    It must have all but `JOBS_VOLUME`'s, and each it has must be readable to its end: in a container, as root there, as
    the operator manual's script leaves archives only root can read on Linux.

    Raises:
        CliError: One is missing or damaged.
    """
    held = [volume for volume in BACKUP_VOLUMES if (folder / archive_name(volume)).is_file()]
    if missing := [archive_name(volume) for volume in BACKUP_VOLUMES if volume not in {*held, JOBS_VOLUME}]:
        raise CliError(f"{folder} isn't a complete backup: it has no {' or '.join(missing)}")
    script = 'for name; do tar -tzf "/backup/$name" > /dev/null || { echo "$name is damaged" >&2; exit 1; }; done'
    if not run_archiver([backup_mount(folder)], script, *map(archive_name, held)):
        raise CliError(f"the backup in {folder} is damaged, or Docker can't read it")
    return held


def read_back(archive: Path) -> None:
    """Check that `archive`, just written, was written whole: gzip's checksum, at its end, matches.

    Not with `check_archives`: Docker Desktop's file sharing may not see a new folder at once, where an old one was.

    Raises:
        CliError: It's cut short or damaged.
    """
    try:
        with gzip.open(archive) as file:
            empty = not file.read(1)  # tar's output never is
            while file.read(2**20):
                pass
    except (OSError, EOFError, zlib.error) as error:
        raise CliError(f"{archive.name} can't be read back: {error}") from error
    if empty:
        raise CliError(f"{archive.name} is empty")


def run_to_the_end(stack: ComposeStack, *args: str) -> bool:
    """Run Compose's command `args` on `stack`, which can be repeated, and return whether it succeeded.

    A signal to browl (`TERMINATION`) may reach Compose too, such as a closed terminal's, and stop it: then again.
    """
    while True:
        signals = TERMINATION.count
        # After a signal, the terminal may be gone, so Compose mustn't write to it.
        if stack.run(*args, capture=signals > 0).returncode == 0:
            return True
        if TERMINATION.count == signals:
            return False


def stop_services(stack: ComposeStack) -> None:
    """Stop the services. If this fails, some may be stopped.

    Raises:
        CliError: They couldn't be stopped, or a signal has ended browl (`TERMINATION`).
    """
    TERMINATION.check()
    if not run_to_the_end(stack, "stop"):
        # After Ctrl-C, Docker goes on stopping a container. Started now, it would still stop, so wait for that.
        run_to_the_end(stack, "stop")
        raise CliError("couldn't stop the services")
    TERMINATION.check()


def start_again(stack: ComposeStack, services: Sequence[str]) -> list[str]:
    """Start `services`, those running before, and return what to tell the operator if that failed, else nothing."""
    if not services or run_to_the_end(stack, "start", *services):
        return []
    return [f"the services didn't start again: {HOW_TO_START}"]


def service_states(config: ComposeConfig, services: Sequence[str], deadline: float) -> list[ServiceState]:
    """Return how each of `services` is doing.

    Raises:
        CliError: Docker failed, didn't answer by the `deadline` (`_run`), or printed what browl doesn't expect.
    """
    # Not the states `docker compose ps` prints: it may show one that keeps exiting as running, with no health.
    containers: dict[str, list[Container]] = {}
    if ids := service_containers(config, deadline):
        result = _run(["docker", "inspect", "--type", "container", "--format", "{{json .}}", *ids], deadline)
        if result.returncode:
            raise CliError(f"couldn't read the containers' states: {result.stderr.strip()}")
        try:
            read = [Container.model_validate_json(line) for line in result.stdout.splitlines()]
        except ValidationError as error:
            raise unreadable("docker inspect", error) from None
        for container in read:
            containers.setdefault(container.config.labels.service, []).append(container)
    one_shot = config.one_shot()
    return [service_state(service, containers.get(service, []), service in one_shot) for service in services]


def wait_until_healthy(config: ComposeConfig, services: Sequence[str], done: str) -> None:
    """Wait until `services`, just started, are healthy, for about `WAIT_TIMEOUT_S` at most.

    Compose's `start` has `--wait` only from 5.0.0, later than `MIN_COMPOSE`, and `up --wait` may recreate containers.

    Args:
        config: The deployment's config (`compose_config`).
        services: The services to wait for.
        done: What the command has done already, to begin the error's message.

    Raises:
        CliError: One failed or wasn't healthy in time, Docker didn't say, or the wait was interrupted.
    """
    deadline = time.monotonic() + WAIT_TIMEOUT_S
    try:
        # From before the first output: after SIGHUP, the terminal may be gone.
        with TERMINATION.raised():
            click.echo("Waiting for the services to be healthy…")
            while pending := [state for state in service_states(config, services, deadline) if not state.ready]:
                if any(state.failed for state in pending) or time.monotonic() >= deadline:
                    described = ", ".join(f"{state.service} {state.description}" for state in pending)
                    names = " ".join(state.service for state in pending)
                    raise CliError(f"{described}. See `browl status` and `browl logs {names}`")
                time.sleep(POLL_S)
    except (CliError, KeyboardInterrupt) as error:
        raise failure(f"{done}, but browl didn't see the site become healthy", error) from error


@contextmanager
def services_stopped(stack: ComposeStack, running: Sequence[str], problems: list[str]) -> Iterator[None]:
    """Stop the services meanwhile, then start those `running` before, even after an error.

    If they don't start, that's added to `problems`, not raised, as the backup may be good.

    Raises:
        CliError: As `stop_services`.
    """
    try:
        stop_services(stack)
        yield
    finally:
        problems += start_again(stack, running)


def write_archives(stack: ComposeStack, volumes: Mapping[str, str], folder: Path) -> None:
    """Write the archives of `volumes` to `folder`, while the services of `stack` are stopped.

    Raises:
        CliError: An archive couldn't be written, or a service was started meanwhile.
    """
    for volume, name in volumes.items():
        click.echo(f"Archiving {name}…")
        script = "tar --numeric-owner -czf - -C /volume ."
        source = mount("volume", name, "/volume", "readonly")
        if not run_archiver([source], script, output=folder / archive_name(volume)):
            raise CliError(f"couldn't archive the volume {name}")
    if running := running_services(stack):
        raise CliError(
            f"{' and '.join(running)} started before the archives were complete, as when another backup ends: "
            "run one at a time"
        )


def failure(what: str, error: BaseException, problems: Sequence[str] = ()) -> CliError:
    """Return the error to report for `error`: `what` failed, why, and any other `problems`.

    After a signal (`TERMINATION`), that's why, with its exit status, whatever failed as a result.
    """
    cause = TERMINATION.error() or error
    reason = "interrupted" if isinstance(cause, KeyboardInterrupt) else str(cause)
    return CliError(
        ". Also, ".join([f"{what}: {reason}", *problems]), cause.exit_code if isinstance(cause, CliError) else 1
    )


env_file_option = click.option(
    "--env-file",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help=f"The deployment's settings (default: {ENV_FILE} in the current directory).",
)
passes_options_to_compose = {"ignore_unknown_options": True, "allow_interspersed_args": False}
"""The settings of a command that passes the options it doesn't know on to Compose, with its arguments."""


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(browl.__version__, message="%(version)s")
def main() -> None:
    """Run browl, an OWL ontology browser, with Docker Compose and browl's published images."""


@main.command()
@env_file_option
def up(env_file: Path | None) -> None:
    """Start the deployment, and wait for it.

    The deployment in the current directory, with its .env (or --env-file's) settings: it waits until its services are
    healthy.
    """
    run_deployment(env_file, "up", "--detach", "--wait", "--wait-timeout", str(WAIT_TIMEOUT_S), up=True)


@main.command()
@env_file_option
def down(env_file: Path | None) -> None:
    """Stop the deployment; its data stays.

    Removes the containers, not the volumes.
    """
    run_deployment(env_file, "down")


@main.command(context_settings=passes_options_to_compose)
@env_file_option
@click.argument("args", nargs=-1, type=click.UNPROCESSED)
def logs(env_file: Path | None, args: tuple[str, ...]) -> None:
    """Show the deployment's logs.

    Options such as -f and --tail 100, and service names, go to `docker compose logs`.
    """
    run_deployment(env_file, "logs", *args)


@main.command()
@env_file_option
def status(env_file: Path | None) -> None:
    """Show the deployment's containers."""
    run_deployment(env_file, "ps")


@main.command(context_settings=passes_options_to_compose)
@env_file_option
@click.argument("args", nargs=-1, required=True, type=click.UNPROCESSED)
def compose(env_file: Path | None, args: tuple[str, ...]) -> None:
    """Run a Compose command on the deployment.

    As `docker compose` would with the packaged file, e.g. `browl compose exec app sh`.
    """
    run_deployment(env_file, *args)


@main.command()
@env_file_option
@click.option(
    "--output-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=BACKUPS,
    show_default=True,
    help="The directory to make the backup's folder in.",
)
@TERMINATION.handled()
def backup(env_file: Path | None, output_dir: Path) -> None:
    """Back up the deployment's data.

    Archives the data, fuseki and jobs volumes to a new folder, named with the project and the time. The services are
    stopped meanwhile, then started again if they were running, and it waits until they're healthy.

    Keep the backup secret: it holds the key that signs sign-ins, and the users' email addresses.
    """
    stack, _ = deployment(env_file)
    check_docker()
    config = compose_config(stack)
    volumes = backed_up_volumes(config)
    pull_archiver()
    running = running_services(stack)
    check_startable(config, running, created_services(config))
    folder = output_dir.expanduser().resolve() / f"{config.name}-{datetime.now():%Y-%m-%d-%H%M%S}"
    partial = folder.with_name(folder.name + PARTIAL_SUFFIX)
    if folder.exists():
        raise CliError(f"there's a backup in {folder} already: try again")
    try:
        folder.parent.mkdir(parents=True, exist_ok=True)
        partial.mkdir(mode=0o700)
    except OSError as error:
        raise CliError(f"couldn't make the backup's folder: {error}") from error
    problems: list[str] = []
    try:
        with services_stopped(stack, running, problems):
            write_archives(stack, volumes, partial)
        with TERMINATION.raised():
            for volume in volumes:
                read_back(partial / archive_name(volume))
        partial.rename(folder)
    except BaseException as error:
        shutil.rmtree(partial, ignore_errors=True)
        if isinstance(error, CliError | OSError | KeyboardInterrupt):
            raise failure("the backup failed, and was removed", error, problems) from error
        raise
    click.echo(f"The backup is in {folder}:")
    for volume in volumes:
        name = archive_name(volume)
        click.echo(f"  {name}  {(folder / name).stat().st_size / 1000:,.0f} kB")
    if problems:
        raise CliError(f"the backup is complete, but {' and '.join(problems)}")
    if running:
        wait_until_healthy(config, running, "the backup is complete")


@main.command()
@env_file_option
@click.option("--yes", "-y", is_flag=True, help="Don't ask before replacing the deployment's data.")
@click.argument("folder", type=click.Path(exists=True, file_okay=False, resolve_path=True, path_type=Path))
@TERMINATION.handled()
def restore(env_file: Path | None, yes: bool, folder: Path) -> None:
    """Replace the deployment's data with a backup's.

    FOLDER is one that `browl backup` made. Everything on the volumes it holds is deleted, after the backup is checked
    and you confirm. The services are stopped meanwhile, then started, even if they weren't running before, and it waits
    until they're healthy.
    """
    stack, _ = deployment(env_file)
    check_docker()
    config = compose_config(stack)
    names = backed_up_volumes(config)
    created = created_services(config)
    check_startable(config, created, created)
    pull_archiver()
    click.echo(f"Checking the backup in {folder}…")
    volumes = {volume: names[volume] for volume in check_archives(folder)}
    click.echo(
        f"This replaces everything on the volumes {' and '.join(volumes.values())} of the deployment "
        f"{config.name} with the backup in {folder}."
    )
    if JOBS_VOLUME not in volumes:
        click.echo(
            f"The backup has no {archive_name(JOBS_VOLUME)}, as when an older script made it, so {names[JOBS_VOLUME]} "
            "is left as it is: until the next upload, the site may offer no ontology file for download, or another "
            "load's."
        )
    if not yes:
        with TERMINATION.raised():
            click.confirm("Delete the deployment's current data, and restore the backup?", abort=True)
    running = running_services(stack)
    click.echo("Restoring…")
    try:
        stop_services(stack)
    except CliError as error:
        raise failure("nothing was deleted or restored", error, start_again(stack, running)) from error
    mounts = [mount("volume", name, f"/volumes/{volume}") for volume, name in volumes.items()]
    # All are emptied before any is unpacked, so a failure never leaves one volume's old data with another's new.
    script = """
        find /volumes -mindepth 2 -delete
        while [ $# -gt 0 ]; do
            tar --numeric-owner -xzpf "/backup/$2" -C "/volumes/$1"
            shift 2
        done
    """
    archives = [arg for volume in volumes for arg in (volume, archive_name(volume))]
    try:
        if not run_archiver([backup_mount(folder), *mounts], script, *archives):
            raise CliError("couldn't replace the volumes' content")
    except CliError as error:
        raise CliError(
            f"the restore failed ({error}), so the deployment's data is incomplete, and its services are left stopped: "
            "fix the cause, then run the same `browl restore` again",
            error.exit_code,
        ) from error
    if not created:
        click.echo("The backup is restored. Start the deployment with `browl up`, or `make up` in a clone.")
        return
    if not run_to_the_end(stack, "start", *created):
        raise CliError(f"the backup is restored, but the services didn't start: {HOW_TO_START}")
    wait_until_healthy(config, created, "the backup is restored")
    click.echo("The backup is restored, and the services are healthy.")


@main.command()
@click.argument("file", required=False, type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option(
    "--port", type=click.IntRange(1, 65535), default=DEMO_DEFAULT_PORT, show_default=True, help="The port on localhost."
)
@click.option(
    "--reasoner",
    type=click.Choice([reasoner.value for reasoner in Reasoner]),
    default=Reasoner.ELK.value,
    show_default=True,
    help=(
        "How to classify the ontology before serving it: none serves it as uploaded; elk adds inferred subclasses, "
        "fast, but only for OWL 2 EL; hermit covers all of OWL 2 DL, but can be much slower."
    ),
)
@click.option("--no-browser", is_flag=True, help="Don't open the browser.")
@click.option("--down", "remove", is_flag=True, help="Remove the demo, its data included.")
def demo(file: Path | None, port: int, reasoner: str, no_browser: bool, remove: bool) -> None:
    """Try browl, with a demo on this computer.

    Starts browl on localhost only, loads FILE (default: a small demo ontology), and opens it in the browser.
    Authentication is off, so anyone who can reach the port on this computer is an admin. The demo is apart from any
    deployment: its own Compose project, browl-demo, and volumes; it doesn't restart with Docker.
    """
    stack = demo_stack(port)
    if remove:
        check_docker()
        stack.run("down", "--volumes", check=True)
        return
    ontology = file or DEMO_ONTOLOGY
    check_images()
    check_docker()
    running = demo_port(stack)
    if running is None and not port_free(port):
        raise CliError(f"port {port} is in use: name another with --port")
    if running is not None and running != port:
        raise CliError(
            f"the demo is running on port {running}: use --port {running}, or remove it first with `browl demo --down`"
        )
    click.echo(f"Starting browl's demo (Compose project {DEMO_PROJECT}); the first run downloads its images.")
    if stack.run("up", "--detach", "--wait", "--wait-timeout", str(WAIT_TIMEOUT_S)).returncode:
        show_sandbox_log(stack)
        raise CliError(f"the demo didn't start: `docker compose -p {DEMO_PROJECT} logs` may say why")
    click.echo(f"Loading {ontology.name}…")
    try:
        wait_for_load(port, upload(port, ontology, reasoner))
    except KeyboardInterrupt:
        click.echo("Stopped waiting; the demo is still running. Remove it with `browl demo --down`.", err=True)
        raise click.exceptions.Exit(130) from None
    url = f"http://127.0.0.1:{port}/"
    click.echo(
        f"browl's demo is at {url}. Authentication is off: anyone who can reach port {port} on this computer is an "
        "admin. Remove the demo with `browl demo --down`."
    )
    if not no_browser:
        webbrowser.open(url)


@main.command()
def version() -> None:
    """Show browl's version."""
    click.echo(browl.__version__)
