"""The `browl` command: run browl's published images with Docker Compose (#241).

browl needs Java, ROBOT, Jena, Fuseki and the sandbox, so the command runs the compose file packaged with browl
(`browl/deploy/docker-compose.yml`) rather than browl itself. It uses only the standard library, so it starts quickly
and imports none of the app (`tests/test_cli.py`).

- `browl up`, `down`, `logs`, `status` and `compose` run a deployment from the current directory, with its `.env` (or
  `--env-file`'s file) for settings, as `docker compose --project-directory . -f <packaged file>` would, and its
  `docker-compose.override.yml`, if any.
- `browl demo [FILE]` runs a stack of its own, `browl-demo` (`browl/deploy/demo.yml`), on localhost only with
  authentication off, loads FILE or the bundled demo ontology, waits for the load, and opens the browser.
"""

import argparse
import http.client
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
import webbrowser
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from html import unescape
from pathlib import Path

import browl

DEPLOY = Path(__file__).parent / "deploy"
COMPOSE_FILE = DEPLOY / "docker-compose.yml"
"""The packaged compose file, which runs the published images of browl's version."""
DEMO_FILE = DEPLOY / "demo.yml"
"""The demo's changes to the compose file."""
DEMO_ONTOLOGY = DEPLOY / "pets.ttl"
"""The ontology `browl demo` loads unless given one; the manual's screenshots show it too."""
DEMO_PROJECT = "browl-demo"
"""The demo's Compose project, so its containers and volumes are apart from a deployment's (`browl`)."""
DEMO_PORT = 8765
"""The demo's default port on localhost: not 8000, a deployment's default, so both can run."""
ENV_FILE = ".env"
"""A deployment's settings file, in the current directory unless `--env-file` names another."""
OVERRIDE_FILE = "docker-compose.override.yml"
"""A deployment's changes to the packaged file, if its directory has one, such as images pinned by digest: Compose's
own name for such a file, which it reads only without `-f`."""

MIN_COMPOSE = (2, 24, 4)
"""The oldest Compose that reads the compose files: `env_file`'s `required` needs 2.24.0, and `!override` 2.24.4."""
WAIT_TIMEOUT_S = 300
"""How long `up` waits for the services to be healthy, once their images are pulled."""
POLL_S = 1.0
"""How often `browl demo` checks whether the load has finished."""
HTTP_TIMEOUT_S = 30
"""How long `browl demo` waits for each response from the app."""

RESERVED_PREFIX = "_browl"
"""The demo's `RESERVED_PREFIX`: the default, as demo.yml doesn't set it."""
UPLOAD_PATH = f"/{RESERVED_PREFIX}/admin/upload"
STATUS_PATH = f"/{RESERVED_PREFIX}/admin/status"
ONTOLOGY_PATH = f"/{RESERVED_PREFIX}/api/v1/ontology"
"""The API's home page metadata: 200 once an ontology is ready, 503 with `Retry-After` while a load runs."""
REASONERS = ("none", "elk", "hermit")
"""The upload form's reasoners (`browl.jobtypes.Reasoner`), which this module can't import."""
REFUSAL = re.compile(r'<p id="upload-error"[^>]*>(.*?)</p>', re.DOTALL)
"""The upload page's reason for a refused upload (`admin/upload.html`)."""

PASSING_ON = frozenset({"logs", "compose"})
"""The commands that pass the arguments they don't know on to Compose."""
RELEASE = re.compile(r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)((a|b|rc)(0|[1-9]\d*))?")
"""A release's version, whose images are published: scripts/tag-grammar.sh's grammar (tests/test_release.py)."""
IMAGE_TAG = re.compile(r"\$\{BROWL_IMAGE_TAG:-([^}]*)\}")
"""The packaged file's image tags, whose default is the version browl was built with."""
PLACEHOLDER = "0.0.0"
"""The packaged file's version in a source checkout, which building browl replaces (pyproject.toml)."""
IMAGE_TAG_SETTING = re.compile(r"^\s*BROWL_IMAGE_TAG\s*=\s*\S", re.MULTILINE)
"""A settings file's `BROWL_IMAGE_TAG`, for Compose."""

GET_DOCKER = "https://docs.docker.com/get-started/get-docker/"
OPERATOR_MANUAL = "https://github.com/jclerman/browl/blob/main/docs/manual/operator.md"


class CliError(Exception):
    """A problem to report in a line, with no traceback; the command exits with status 1."""


@dataclass(frozen=True)
class Stack:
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

    def run(self, *args: str, capture: bool = False) -> subprocess.CompletedProcess[str]:
        """Run Compose's command `args` on this project, its output captured if `capture`, else shown."""
        return subprocess.run(
            self.command(*args), env=os.environ | dict(self.variables), check=False, capture_output=capture, text=True
        )


def deployment(env_file: Path | None, *, required: bool) -> Stack:
    """Return the deployment in the current directory, with `env_file`'s settings, else its `.env`'s, if any.

    Compose reads the file for the compose file's variables (`--env-file`), and the app for its settings
    (`BROWL_ENV_FILE`). The directory's `OVERRIDE_FILE`, if any, comes after the packaged file.

    Raises:
        CliError: `env_file` doesn't exist, or there's no `.env` and it's `required`.
    """
    options = ["--project-directory", str(Path.cwd())]
    variables = {}
    if env_file is None and (Path.cwd() / ENV_FILE).is_file():
        env_file = Path(ENV_FILE)
    if env_file is not None:
        if not env_file.is_file():
            raise CliError(f"no settings file {str(env_file)!r}")
        env_file = env_file.resolve()
        options += ["--env-file", str(env_file)]
        variables["BROWL_ENV_FILE"] = str(env_file)
    elif required:
        raise CliError(
            f"no {ENV_FILE} in {Path.cwd()}: write one as {OPERATOR_MANUAL}#using-the-published-images says, "
            "or name one with --env-file"
        )
    options += ["-f", str(COMPOSE_FILE)]
    if (override := Path.cwd() / OVERRIDE_FILE).is_file():
        options += ["-f", str(override)]
    return Stack(tuple(options), variables)


def demo(port: int) -> Stack:
    """Return the demo's stack, its app on `port` on localhost."""
    return Stack(("-p", DEMO_PROJECT, "-f", str(COMPOSE_FILE), "-f", str(DEMO_FILE)), {"BROWL_DEMO_PORT": str(port)})


def compose_version(text: str) -> tuple[int, ...] | None:
    r"""Return the version `docker compose version --short` printed, or None if it isn't one.

    Examples:
        >>> compose_version("v2.24.4\n"), compose_version("5.7.0"), compose_version("dev")
        ((2, 24, 4), (5, 7, 0), None)
    """
    match = re.match(r"v?(\d+)\.(\d+)\.(\d+)", text.strip())
    return None if match is None else tuple(int(part) for part in match.groups())


def check_docker() -> None:
    """Check that Docker, Compose and Docker's daemon are there, before anything starts.

    Raises:
        CliError: One is missing, or Compose is too old.
    """
    if shutil.which("docker") is None:
        raise CliError(f"browl runs in Docker, but there's no `docker` command: install Docker ({GET_DOCKER})")
    result = _run(["docker", "compose", "version", "--short"])
    if result.returncode:
        raise CliError(f"browl needs Docker Compose (`docker compose`), which isn't installed ({GET_DOCKER})")
    minimum = ".".join(map(str, MIN_COMPOSE))
    version = compose_version(result.stdout)
    if version is not None and version < MIN_COMPOSE:
        raise CliError(f"browl needs Docker Compose {minimum} or later, not {result.stdout.strip()}")
    result = _run(["docker", "info", "--format", "{{.ServerVersion}}"])
    if result.returncode:
        reason = (result.stderr.strip().splitlines() or ["no reason given"])[-1]
        raise CliError(f"Docker isn't running, or browl can't reach it: start Docker and try again ({reason})")


def check_images(env_file: str | None = None) -> None:
    """Check that the images to run are a release's, so they're published, before anything starts.

    They're `BROWL_IMAGE_TAG`'s, from the environment or `env_file`, else browl's own version, which isn't a release's
    in a source checkout (0.0.0) or a build between releases.

    Raises:
        CliError: They're browl's own version, and that isn't a release's.
    """
    if os.environ.get("BROWL_IMAGE_TAG") or (env_file and IMAGE_TAG_SETTING.search(Path(env_file).read_text())):
        return
    match = IMAGE_TAG.search(COMPOSE_FILE.read_text())
    if match is None or match.group(1) == PLACEHOLDER or not RELEASE.fullmatch(match.group(1)):
        raise CliError(
            f"this browl, {browl.__version__}, isn't a release, so it has no published images: "
            "set BROWL_IMAGE_TAG to a release's version, such as 0.2.0"
        )


def _run(command: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, check=False, capture_output=True, text=True)


def port_free(port: int) -> bool:
    """Return whether `port` on localhost is free for the demo to listen on."""
    with socket.socket() as sock:
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def demo_running(stack: Stack) -> bool:
    """Return whether the demo's app is running, so its port is in use by the demo itself."""
    result = stack.run("ps", "--status", "running", "--quiet", "app", capture=True)
    return result.returncode == 0 and bool(result.stdout.strip())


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

    Raises:
        CliError: The app refused it.
    """
    boundary = uuid.uuid4().hex
    head, tail = multipart(boundary, reasoner, ontology.name)
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=HTTP_TIMEOUT_S)
    try:
        connection.putrequest("POST", UPLOAD_PATH)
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
        body = response.read().decode("utf-8", "replace")
    except OSError as error:
        raise CliError(f"couldn't upload {ontology}: {error}") from error
    finally:
        connection.close()
    if response.status != http.client.SEE_OTHER:
        match = REFUSAL.search(body)
        reason = unescape(re.sub(r"<[^>]+>", "", match.group(1))).strip() if match else f"HTTP {response.status}"
        raise CliError(reason)


def wait_for_load(port: int) -> None:
    """Wait for the demo's load job to end.

    Raises:
        CliError: The load failed.
    """
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # localhost: never through a proxy
    while True:
        try:
            with opener.open(f"http://127.0.0.1:{port}{ONTOLOGY_PATH}", timeout=HTTP_TIMEOUT_S):
                return
        except urllib.error.HTTPError as error:
            if error.code != http.client.SERVICE_UNAVAILABLE or "Retry-After" not in error.headers:
                raise CliError(f"the load failed: see http://127.0.0.1:{port}{STATUS_PATH}") from error
        except OSError:
            pass  # e.g. the app restarting; it's healthy again soon, or its logs say why not
        time.sleep(POLL_S)


def run_demo(args: argparse.Namespace) -> int:
    """Run `browl demo`: start the demo, load the ontology, and open the browser; or remove it, with `--down`."""
    stack = demo(args.port)
    if args.down:
        check_docker()
        return stack.run("down", "--volumes").returncode
    ontology: Path = args.file or DEMO_ONTOLOGY
    if not ontology.is_file():
        raise CliError(f"no file {str(ontology)!r}")
    check_images()
    check_docker()
    if not demo_running(stack) and not port_free(args.port):
        raise CliError(f"port {args.port} is in use: name another with --port")
    print(f"Starting browl's demo (Compose project {DEMO_PROJECT}); the first run downloads its images.")
    if stack.run("up", "--detach", "--wait", "--wait-timeout", str(WAIT_TIMEOUT_S)).returncode:
        raise CliError(f"the demo didn't start: `docker compose -p {DEMO_PROJECT} logs` may say why")
    print(f"Loading {ontology.name}…")
    upload(args.port, ontology, args.reasoner)
    wait_for_load(args.port)
    url = f"http://127.0.0.1:{args.port}/"
    print(f"browl's demo is at {url} (on this computer only). Remove it with `browl demo --down`.")
    if not args.no_browser:
        webbrowser.open(url)
    return 0


def run_deployment(command: str, extra: Sequence[str], env_file: Path | None) -> int:
    """Run `browl up`, `down`, `logs`, `status` or `compose` on the deployment in the current directory."""
    stack = deployment(env_file, required=command == "up")
    if command == "up":
        check_images(stack.variables["BROWL_ENV_FILE"])
    check_docker()
    arguments = {
        "up": ["up", "--detach", "--wait", "--wait-timeout", str(WAIT_TIMEOUT_S)],
        "down": ["down"],
        "logs": ["logs", *extra],
        "status": ["ps"],
        "compose": list(extra),
    }[command]
    return stack.run(*arguments).returncode


def parser() -> argparse.ArgumentParser:
    """Return the command's argument parser."""
    main_parser = argparse.ArgumentParser(
        prog="browl",
        description="Run browl, an OWL ontology browser, with Docker Compose and browl's published images.",
    )
    main_parser.add_argument("--version", action="version", version=f"browl {browl.__version__}")
    commands = main_parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    env_file = argparse.ArgumentParser(add_help=False)
    env_file.add_argument(
        "--env-file",
        type=Path,
        metavar="FILE",
        help=f"the deployment's settings (default: {ENV_FILE} in the current directory)",
    )
    commands.add_parser(
        "up", parents=[env_file], help="start the deployment in the current directory, and wait until it's healthy"
    )
    commands.add_parser("down", parents=[env_file], help="stop the deployment and remove its containers (not its data)")
    commands.add_parser(
        "logs", parents=[env_file], help="show the deployment's logs; options such as -f go to `docker compose logs`"
    )
    commands.add_parser("status", parents=[env_file], help="show the deployment's containers")
    commands.add_parser(
        "compose",
        parents=[env_file],
        help="run a `docker compose` command on the deployment, e.g. `browl compose exec app sh`",
        usage="browl compose [--env-file FILE] COMPOSE_COMMAND ...",
    )
    demo_parser = commands.add_parser(
        "demo", help="try browl: run a demo on this computer only, load an ontology, and open it in the browser"
    )
    demo_parser.add_argument(
        "file", nargs="?", type=Path, metavar="FILE", help="the ontology to load (default: a small demo ontology)"
    )
    demo_parser.add_argument(
        "--port", type=int, default=DEMO_PORT, help=f"the port on localhost (default: {DEMO_PORT})"
    )
    demo_parser.add_argument(
        "--reasoner", choices=REASONERS, default="elk", help="the reasoner to load the ontology with (default: elk)"
    )
    demo_parser.add_argument("--no-browser", action="store_true", help="don't open the browser")
    demo_parser.add_argument("--down", action="store_true", help="remove the demo, its data included")
    commands.add_parser("version", help="show browl's version")
    return main_parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the `browl` command with `argv` (default: the command line's), and return its exit status."""
    main_parser = parser()
    args, extra = main_parser.parse_known_args(argv)
    if extra and args.command not in PASSING_ON:
        main_parser.error(f"unrecognized arguments: {' '.join(extra)}")
    try:
        if args.command == "version":
            print(browl.__version__)
            return 0
        if args.command == "demo":
            return run_demo(args)
        return run_deployment(args.command, extra, args.env_file)
    except CliError as error:
        print(f"browl: error: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("browl: stopped; anything it started is still running", file=sys.stderr)
        return 130
