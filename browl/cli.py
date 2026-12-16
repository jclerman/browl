"""The `browl` command: run browl's published images with Docker Compose (#241).

browl needs Java, ROBOT, Jena, Fuseki and the sandbox, so the command runs the compose file packaged with browl
(`browl/deploy/docker-compose.yml`) rather than browl itself: a deployment in the current directory, or a demo of its
own. It imports only click, the standard library and browl's modules that use only those (`browl.routes`,
`browl.jobtypes`), so it starts quickly and needs none of the app's dependencies (`tests/test_cli.py`).
"""

import http.client
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import time
import uuid
import webbrowser
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import click

import browl
from browl.jobtypes import Reasoner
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
"""How long `up` waits for the services to be healthy, once their images are pulled."""
POLL_S = 1.0
"""How often `browl demo` checks whether the load has finished."""
HTTP_TIMEOUT_S = 30
"""How long `browl demo` waits for each response from the app."""
MAX_UNANSWERED_POLLS = 60
"""How many polls in a row the app may leave unanswered, e.g. while it restarts, before `browl demo` gives up."""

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
OPERATOR_MANUAL = "https://github.com/jclerman/browl/blob/main/docs/manual/operator.md"


class CliError(click.ClickException):
    """A problem to report in a line, with no traceback; the command exits with status 1."""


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
        interrupt = signal.signal(signal.SIGINT, lambda signum, frame: None)  # Compose has the default handler
        try:
            result = subprocess.run(
                self.command(*args),
                env=os.environ | dict(self.variables),
                check=False,
                capture_output=capture,
                text=True,
            )
        finally:
            signal.signal(signal.SIGINT, interrupt)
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


def _run(command: Sequence[str]) -> subprocess.CompletedProcess[str]:
    """Run `command`, which checks Docker, its output captured."""
    return subprocess.run(command, check=False, capture_output=True, text=True)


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


def upload(port: int, ontology: Path, reasoner: str) -> None:
    """Upload `ontology` to the demo's app, streamed from the file, to load with `reasoner`.

    It asks for JSON, for a refusal's reason (`browl.admin.refusal`).

    Raises:
        CliError: The app refused it, or couldn't be reached.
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


def wait_for_load(port: int) -> None:
    """Wait for the demo's load job to end, polling the API's ontology metadata.

    That's 200 once an ontology is ready, 503 with `Retry-After` while a load runs, and 503 without it once a load has
    failed.

    Raises:
        CliError: The load failed, or the app stopped answering (`MAX_UNANSWERED_POLLS`).
    """
    unanswered = 0
    while True:
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=HTTP_TIMEOUT_S)
        try:
            connection.request("GET", route_path("ontology"))
            response = connection.getresponse()
            response.read()
        except (OSError, http.client.HTTPException) as error:  # e.g. the app restarting
            unanswered += 1
            if unanswered >= MAX_UNANSWERED_POLLS:
                raise CliError(
                    f"the demo's app stopped answering: `docker compose -p {DEMO_PROJECT} logs app` may say why"
                ) from error
        else:
            unanswered = 0
            if response.status == http.client.OK:
                return
            if response.status != http.client.SERVICE_UNAVAILABLE or response.getheader("Retry-After") is None:
                raise CliError(f"the load failed: see http://127.0.0.1:{port}{route_path('status')}")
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
        upload(port, ontology, reasoner)
        wait_for_load(port)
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
