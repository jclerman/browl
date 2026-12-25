"""The `browl` command: run browl's published images with Docker Compose (#241).

browl needs Java, ROBOT, Jena, Fuseki and the sandbox, so the command runs the compose file packaged with browl
(`browl/deploy/docker-compose.yml`) rather than browl itself: a deployment in the current directory, or a demo of its
own. It imports only click, the standard library and browl's modules that use only those (`browl.routes`,
`browl.enums`), so it starts quickly and needs none of the app's dependencies (`tests/test_cli.py`).
"""

import gzip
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
import zlib
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import click

import browl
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
"""How long `up` waits for the services to be healthy, once their images are pulled."""
POLL_S = 1.0
"""How often `browl demo` checks whether the load has finished."""
HTTP_TIMEOUT_S = 30
"""How long `browl demo` waits for each response from the app."""
MAX_UNANSWERED_POLLS = 60
"""How many polls in a row the app may leave unanswered, e.g. while it restarts, before `browl demo` gives up."""

BACKUP_VOLUMES = ("data", "fuseki")
"""The compose file's volumes that a backup holds, each as `archive_name`; `jobs` and `sandbox` need none."""
BACKUPS = Path("~/browl-backups")
"""The directory `browl backup` puts each backup's folder in, unless `--output-dir` names another."""
PARTIAL_SUFFIX = ".partial"
"""Ends the name of a backup's folder until the backup is complete."""
ARCHIVER_IMAGE = "debian:trixie-slim"
"""The image whose tar and gzip write, check and unpack a backup's archives."""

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


@contextmanager
def ctrl_c_left_to_the_child() -> Iterator[None]:
    """Leave Ctrl-C to the command run meanwhile, which gets it from the terminal too, so it can stop what it started.

    browl then goes on once that command has exited.
    """
    interrupt = signal.signal(signal.SIGINT, lambda signum, frame: None)  # the child has the default handler
    try:
        yield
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
        raise CliError(f"`docker compose {args[0]}` failed: {result.stderr.strip()}")
    return result.stdout


def backed_up_volumes(stack: ComposeStack) -> tuple[str, dict[str, str]]:
    """Return the project's name, and Docker's name for each of `BACKUP_VOLUMES`, as Compose resolves them.

    Raises:
        CliError: A volume doesn't exist, so there's no such deployment here. Docker would create it, empty.
    """
    config = json.loads(compose_output(stack, "config", "--format", "json"))
    project = config["name"]
    volumes = {volume: config["volumes"][volume]["name"] for volume in BACKUP_VOLUMES}
    missing = [name for name in volumes.values() if _run(["docker", "volume", "inspect", name]).returncode]
    if missing:
        raise CliError(
            f"the deployment {project} has no volume {' or '.join(missing)}: run browl in the deployment's directory, "
            "or to restore to a new host, first create the deployment without starting it "
            "(`browl compose up --no-start`)"
        )
    return project, volumes


def running_services(stack: ComposeStack) -> list[str]:
    """Return the services of `stack` that are running, or that Docker keeps restarting."""
    return compose_output(stack, "ps", "--services", "--status", "running", "--status", "restarting").split()


def pull_archiver() -> None:
    """Pull `ARCHIVER_IMAGE` unless it's there, so a failed download doesn't come after the services have stopped.

    Raises:
        CliError: It couldn't be pulled.
    """
    if _run(["docker", "image", "inspect", ARCHIVER_IMAGE]).returncode:
        with ctrl_c_left_to_the_child():
            failed = subprocess.run(["docker", "pull", "--quiet", ARCHIVER_IMAGE], check=False).returncode
        if failed:
            raise CliError(f"couldn't pull {ARCHIVER_IMAGE}, whose tar makes and unpacks the backups")


def run_archiver(mounts: Sequence[str], script: str, *args: str, output: Path | None = None) -> bool:
    """Run the shell `script` with `args` in a container of `ARCHIVER_IMAGE`, and return whether it succeeded.

    Args:
        mounts: The container's mounts, as `docker run --mount` takes them.
        script: The script, for `sh -e`.
        args: The script's arguments, `$1` on.
        output: A file to create for the script's output, readable only by the user; if None, the output is shown.
    """
    # So Ctrl-C stops it: a shell acts on it only once a command it waits for in the foreground, such as tar, has ended.
    script = f"trap 'kill 0' INT\n({script}\n) &\nwait $!"
    command = ["docker", "run", "--rm", "--init", "--network", "none"]
    for mount in mounts:
        command += ["--mount", mount]
    command += [ARCHIVER_IMAGE, "sh", "-ec", script, "sh", *args]
    with ctrl_c_left_to_the_child():
        if output is None:
            return subprocess.run(command, check=False).returncode == 0
        with open(os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as file:
            return subprocess.run(command, check=False, stdout=file).returncode == 0


def backup_mount(folder: Path) -> str:
    """Return the read-only mount of a backup's `folder`, at /backup."""
    return f"type=bind,src={folder},dst=/backup,readonly"


def check_archives(folder: Path) -> None:
    """Check that the backup in `folder` has each volume's archive, and that each can be read to its end.

    In a container, as root there: the operator manual's script leaves archives only root can read on Linux.

    Raises:
        CliError: One is missing or damaged.
    """
    names = [archive_name(volume) for volume in BACKUP_VOLUMES]
    if missing := [name for name in names if not (folder / name).is_file()]:
        raise CliError(f"{folder} isn't a complete backup: it has no {' or '.join(missing)}")
    script = 'for name; do tar -tzf "/backup/$name" > /dev/null || { echo "$name is damaged" >&2; exit 1; }; done'
    if not run_archiver([backup_mount(folder)], script, *names):
        raise CliError(f"the backup in {folder} is damaged, or Docker can't read it")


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


def write_archives(stack: ComposeStack, volumes: Mapping[str, str], folder: Path) -> bool:
    """Write the archives of `volumes` to `folder`, with the services stopped meanwhile.

    Those that were running are started again, even if a step failed.

    Returns:
        Whether they started again, if any were running.

    Raises:
        CliError: The services couldn't be stopped, or an archive couldn't be written.
    """
    running = running_services(stack)
    started = True
    try:
        if stack.run("stop").returncode:
            raise CliError("couldn't stop the services")
        for volume, name in volumes.items():
            click.echo(f"Archiving {name}…")
            mount = f"type=volume,src={name},dst=/volume,readonly"
            script = "tar --numeric-owner -czf - -C /volume ."
            if not run_archiver([mount], script, output=folder / archive_name(volume)):
                raise CliError(f"couldn't archive the volume {name}")
    finally:
        if running and stack.run("start", *running).returncode:
            started = False
            click.echo("Warning: the services didn't start again", err=True)
    return started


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
def backup(env_file: Path | None, output_dir: Path) -> None:
    """Back up the deployment's data.

    Archives the data and fuseki volumes to a new folder, named with the project and the time. The services are stopped
    meanwhile, then started again if they were running.

    Keep the backup secret: it holds the key that signs sign-ins, and the users' email addresses.
    """
    stack, _ = deployment(env_file)
    check_docker()
    project, volumes = backed_up_volumes(stack)
    pull_archiver()
    folder = output_dir.expanduser().resolve() / f"{project}-{datetime.now():%Y-%m-%d-%H%M%S}"
    partial = folder.with_name(folder.name + PARTIAL_SUFFIX)
    try:
        folder.parent.mkdir(parents=True, exist_ok=True)
        partial.mkdir(mode=0o700)
    except OSError as error:
        raise CliError(f"couldn't make the backup's folder: {error}") from error
    try:
        started = write_archives(stack, volumes, partial)
        for volume in volumes:
            read_back(partial / archive_name(volume))
        partial.rename(folder)
    except BaseException as error:
        shutil.rmtree(partial, ignore_errors=True)
        if isinstance(error, CliError | OSError):
            raise CliError(f"the backup failed, and was removed: {error}") from error
        raise
    click.echo(f"The backup is in {folder}:")
    for volume in volumes:
        name = archive_name(volume)
        click.echo(f"  {name}  {(folder / name).stat().st_size / 1000:,.0f} kB")
    if not started:
        raise CliError("the backup is complete, but the services didn't start again: see `browl status` and logs")


@main.command()
@env_file_option
@click.option("--yes", "-y", is_flag=True, help="Don't ask before replacing the deployment's data.")
@click.argument("folder", type=click.Path(exists=True, file_okay=False, resolve_path=True, path_type=Path))
def restore(env_file: Path | None, yes: bool, folder: Path) -> None:
    """Replace the deployment's data with a backup's.

    FOLDER is one that `browl backup` made. Everything on the data and fuseki volumes is deleted, after the backup is
    checked and you confirm. The services are stopped meanwhile, then started, even if they weren't running before.
    """
    stack, _ = deployment(env_file)
    check_docker()
    project, volumes = backed_up_volumes(stack)
    pull_archiver()
    click.echo(f"Checking the backup in {folder}…")
    check_archives(folder)
    click.echo(
        f"This replaces everything on the volumes {' and '.join(volumes.values())} of the deployment {project} "
        f"with the backup in {folder}."
    )
    if not yes:
        click.confirm("Delete the deployment's current data, and restore the backup?", abort=True)
    running = running_services(stack)
    if stack.run("stop").returncode:
        if running:
            stack.run("start", *running)
        raise CliError("couldn't stop the services, so nothing was deleted or restored")
    click.echo("Restoring…")
    mounts = [f"type=volume,src={name},dst=/volumes/{volume}" for volume, name in volumes.items()]
    # Both are emptied before either is unpacked, so a failure never leaves one volume's old data with the other's new.
    script = """
        find /volumes -mindepth 2 -delete
        for volume; do
            tar --numeric-owner -xzpf "/backup/$volume.tar.gz" -C "/volumes/$volume"
        done
    """
    if not run_archiver([backup_mount(folder), *mounts], script, *volumes):
        raise CliError(
            "the restore failed, so the deployment's data is incomplete, and its services are left stopped: fix the "
            "cause, then run the same `browl restore` again"
        )
    if not compose_output(stack, "ps", "--all", "--quiet").strip():
        click.echo("The backup is restored. Start the deployment with `browl up`, or `make up` in a clone.")
        return
    if stack.run("start").returncode:
        raise CliError("the backup is restored, but the services didn't start: see `browl status` and `browl logs`")
    click.echo("The backup is restored, and the services are started.")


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
