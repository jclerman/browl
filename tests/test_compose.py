"""Tests for the compose files: the packaged one, which runs published images, and the repo's, which builds them.

Both have the same services (DESIGN.md §2.1, O-1).
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import PLUGINS, ROOT, skip_or_fail
from tests.test_version import isolate_git, run

PACKAGED_NAME = "browl/deploy/docker-compose.yml"
PACKAGED = ROOT / PACKAGED_NAME
COMPOSE_FILES = ("docker-compose.yml", "docker/build.yml", PACKAGED_NAME)
"""The repo's file, the builds it adds, and the packaged file it includes."""
VERSION = "9.8.7"
"""The release the built package is tagged."""
WHEEL = f"browl-{VERSION}-py3-none-any.whl"
SDIST = f"browl-{VERSION}.tar.gz"
PRINT_PACKAGED_FILE = 'from importlib.resources import files; print(files("browl") / "deploy" / "docker-compose.yml")'
"""Prints an installed browl's packaged compose file, the one the `browl` command runs (`browl.cli.COMPOSE_FILE`)."""


@pytest.fixture(scope="session")
def buildx(compose: None) -> None:
    """Skip the test (fail it in CI) if `docker buildx`, whose Bake builds the images, is missing."""
    if subprocess.run(["docker", "buildx", "version"], check=False).returncode:
        skip_or_fail("no `docker buildx`")


def environment(**env: str) -> dict[str, str]:
    """Return an environment for Docker with `env`, but none of this process's variables a compose file could read."""
    kept = {name: value for name, value in os.environ.items() if name in ("PATH", "HOME") or name.startswith("DOCKER_")}
    return kept | env


def config(project: Path, *files: Path, name: str | None = None, **env: str) -> dict[str, Any]:
    """Return the config `docker compose config` resolves for `files`, run in `project`.

    `project` is the project directory, as for `browl up`, and with no `files`, Compose finds its default file there.
    The variables come from its `.env`, if any, and `env`. With `name` (`-p`), as for `browl demo`, the project
    directory is the first file's instead.
    """
    options = ["-p", name] if name else ["--project-directory", str(project)] if files else []
    for file in files:
        options += ["-f", str(file)]
    command = ["docker", "compose", *options, "config", "--format", "json"]
    result = subprocess.run(command, check=False, capture_output=True, text=True, env=environment(**env), cwd=project)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def images(tag: str) -> dict[str, str]:
    """Return the published image, tagged `tag`, of each of the packaged file's services."""
    return {
        "app": f"ghcr.io/jclerman/browl:{tag}",
        "fuseki": f"ghcr.io/jclerman/browl-fuseki:{tag}",
        "sandbox": f"ghcr.io/jclerman/browl:{tag}",
        "jobs-init": f"ghcr.io/jclerman/browl:{tag}",
    }


def service_images(resolved: dict[str, Any]) -> dict[str, str]:
    """Return the image of each service of a resolved config."""
    return {name: service["image"] for name, service in resolved["services"].items()}


def repo(tmp_path: Path) -> Path:
    """Return a copy of the repo's compose files, with no `.env`, which would set their variables."""
    copy = tmp_path / "repo"
    for name in COMPOSE_FILES:
        (copy / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / name, copy / name)
    return copy


def deployment(tmp_path: Path, dotenv: str) -> Path:
    """Return an operator's project directory, holding only a `.env` of `dotenv`."""
    project = tmp_path / "deployment"
    project.mkdir()
    (project / ".env").write_text(dotenv)
    return project


def test_packaged_file_runs_the_tagged_images(compose: None, tmp_path: Path) -> None:
    """The packaged file pulls the published images tagged `BROWL_IMAGE_TAG`, and builds none."""
    resolved = config(tmp_path, PACKAGED, BROWL_IMAGE_TAG="1.2.3")
    assert service_images(resolved) == images("1.2.3")
    assert not any("build" in service for service in resolved["services"].values())


def test_packaged_file_in_git_has_no_release(compose: None, tmp_path: Path) -> None:
    """In git, without `BROWL_IMAGE_TAG`, the images have the placeholder tag that building the package replaces."""
    assert service_images(config(tmp_path, PACKAGED)) == images("0.0.0")


@pytest.fixture(scope="module")
def built(plugin: None, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """Return the directory of the wheel and sdist that `poetry build` makes from browl's files at the tag `VERSION`.

    The project is a git repository of what the build reads: pyproject.toml, its readme and license, the package's
    `__init__.py` and the packaged compose file. Its `.poetry` links to this checkout's plugins. The directory's
    `from-sdist` holds a wheel pip builds from the sdist, as a PyPI install of the sdist would (#242), through the
    plugin's build backend, run without build isolation by Poetry's Python, which has the backend's requirements.
    """
    project = tmp_path_factory.mktemp("built") / "repo"
    sources = ["pyproject.toml", "README.md", "LICENSE", "browl/__init__.py", PACKAGED_NAME]
    for name in sources:
        (project / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / name, project / name)
    (project / ".poetry").symlink_to(PLUGINS)
    dist = project / "dist"
    # Poetry's own Python, the first `Executable:` of `poetry debug info` (the second is the project's virtualenv).
    info = run(ROOT, "poetry", "debug", "info")
    poetry_python = next(line.split(":", 1)[1].strip() for line in info.splitlines() if line.startswith("Executable:"))
    with pytest.MonkeyPatch.context() as monkeypatch:
        isolate_git(monkeypatch)
        run(project, "git", "init", "--quiet", "--initial-branch=main")
        run(project, "git", "add", *sources)
        run(project, "git", "commit", "--quiet", "--message", "Release")
        run(project, "git", "tag", "--annotate", "--message", VERSION, VERSION)
        run(project, "poetry", "build", "--output", "dist")
        # The plugin restores the files it rewrote for the build.
        assert run(project, "git", "status", "--porcelain", "--untracked-files=no") == ""
        monkeypatch.setenv("PYTHONPATH", str(PLUGINS / "plugins"))
        pip = [sys.executable, "-m", "pip", "--python", poetry_python, "wheel", "--quiet", "--no-deps", "--no-index"]
        run(project.parent, *pip, "--no-build-isolation", "--wheel-dir", str(dist / "from-sdist"), str(dist / SDIST))
    yield dist


def wheel_file(wheel: Path, name: str) -> str:
    """Return the text of a file in a wheel."""
    with zipfile.ZipFile(wheel) as archive:
        return archive.read(name).decode()


def test_build_writes_the_version_into_the_packaged_file(built: Path) -> None:
    """The packages' packaged file defaults the images' tag to the package's version; nothing else changes.

    So do the wheel's and the sdist's, and a wheel built from the sdist's, which also has the version. Their
    `__init__.py` is git's: browl reads its version from its metadata, so the plugin's default substitution of
    `__version__` mustn't match it.
    """
    image_lines = [line for line in PACKAGED.read_text().splitlines() if "${BROWL_IMAGE_TAG:-0.0.0}" in line]
    assert len(image_lines) == 2
    expected = PACKAGED.read_text().replace("${BROWL_IMAGE_TAG:-0.0.0}", f"${{BROWL_IMAGE_TAG:-{VERSION}}}")
    init = (ROOT / "browl" / "__init__.py").read_text()
    with tarfile.open(built / SDIST) as sdist:
        for name, contents in ((PACKAGED_NAME, expected), ("browl/__init__.py", init)):
            file = sdist.extractfile(f"browl-{VERSION}/{name}")
            assert file is not None
            assert file.read().decode() == contents
    for wheel in (built / WHEEL, built / "from-sdist" / WHEEL):
        assert wheel_file(wheel, PACKAGED_NAME) == expected
        assert wheel_file(wheel, "browl/__init__.py") == init
        assert f"\nVersion: {VERSION}\n" in wheel_file(wheel, f"browl-{VERSION}.dist-info/METADATA")


def test_build_pins_the_readme_links_to_the_version(built: Path) -> None:
    """The packages' README, and the long description in their metadata, link to the repo's files at the version's tag.

    The README's links to the repo's files are on `main` (tests/test_readme.py), which the build replaces, so a
    release's page on PyPI links to its own files. scripts/check-wheel.sh, which CI and the release run, passes on the
    wheels.
    """
    readme = (ROOT / "README.md").read_text()
    expected = readme.replace("/jclerman/browl/blob/main/", f"/jclerman/browl/blob/{VERSION}/")
    expected = expected.replace("/jclerman/browl/main/", f"/jclerman/browl/{VERSION}/")
    assert expected != readme
    with tarfile.open(built / SDIST) as sdist:
        texts = {}
        for name in ("README.md", "PKG-INFO"):
            file = sdist.extractfile(f"browl-{VERSION}/{name}")
            assert file is not None
            texts[name] = file.read().decode()
    assert texts["README.md"] == expected
    # The metadata's body is the long description, with a newline more in the wheels.
    assert texts["PKG-INFO"].rstrip().endswith(expected.rstrip())
    for wheel in (built / WHEEL, built / "from-sdist" / WHEEL):
        assert wheel_file(wheel, f"browl-{VERSION}.dist-info/METADATA").rstrip().endswith(expected.rstrip())
        run(ROOT, "scripts/check-wheel.sh", str(wheel), VERSION)


def test_check_wheel_refuses_another_version(built: Path) -> None:
    """scripts/check-wheel.sh fails, saying why, for a version other than the wheel's."""
    result = subprocess.run(
        ["scripts/check-wheel.sh", str(built / WHEEL), "9.9.9"], cwd=ROOT, capture_output=True, text=True, check=False
    )
    assert result.returncode == 1
    assert "its version isn't 9.9.9" in result.stderr


def test_installed_package_runs_its_release(compose: None, built: Path, tmp_path: Path) -> None:
    """The installed wheel's packaged file, run from a directory with a `.env`, runs its release.

    The file is in the (non-editable) install, and with `--project-directory`, as `browl up` runs it, that directory's
    `.env` sets the app's settings.
    """
    venv = tmp_path / "venv"
    run(tmp_path, sys.executable, "-m", "venv", "--without-pip", str(venv))
    python = str(venv / "bin" / "python")
    pip = [sys.executable, "-m", "pip", "--python", python]
    run(tmp_path, *pip, "install", "--quiet", "--no-deps", "--no-index", str(built / WHEEL))
    project = deployment(tmp_path, "BASE_URL=http://example.test\n")
    path = Path(run(project, python, "-c", PRINT_PACKAGED_FILE))
    assert path.is_relative_to(venv)
    resolved = config(project, path)
    assert service_images(resolved) == images(VERSION)
    assert resolved["services"]["app"]["environment"]["BASE_URL"] == "http://example.test"


def test_project_directory_env_configures_the_stack(compose: None, tmp_path: Path) -> None:
    """With `--project-directory`, that directory's `.env` sets the app's settings and the compose file's variables.

    So an operator runs the packaged file, inside the installed package, from a directory of their own.
    """
    project = deployment(tmp_path, "BASE_URL=http://example.test\nBROWL_PORT=8299\n")
    resolved = config(project, PACKAGED)
    assert resolved["services"]["app"]["environment"]["BASE_URL"] == "http://example.test"
    assert [port["published"] for port in resolved["services"]["app"]["ports"]] == ["8299"]


def unbuilt(resolved: dict[str, Any]) -> dict[str, Any]:
    """Return a resolved config without its services' builds and images, or its extensions (`x-…`), the anchors."""
    services = {
        name: {key: value for key, value in service.items() if key not in ("build", "image")}
        for name, service in resolved["services"].items()
    }
    return {key: value for key, value in resolved.items() if not key.startswith("x-")} | {"services": services}


def test_development_file_builds_the_same_services(compose: None, tmp_path: Path) -> None:
    """The repo's file, which plain `docker compose` finds, is the packaged file with builds for its images.

    Both resolved from a copy of the files with no `.env`, so a developer's settings don't hide a difference.
    """
    copy = repo(tmp_path)
    development = config(copy)
    for service in development["services"].values():
        assert "build" in service
        # Compose's own image names, which CI's and the release workflow's builds tag.
        assert "image" not in service
    assert unbuilt(development) == unbuilt(config(copy, copy / PACKAGED_NAME))


def test_development_file_bakes_the_images(buildx: None, tmp_path: Path) -> None:
    """Bake, as `make images` and CI run it on the repo's file, builds the services' images from source."""
    command = ["docker", "buildx", "bake", "-f", "docker-compose.yml", "--print"]
    result = subprocess.run(command, check=False, capture_output=True, text=True, env=environment(), cwd=repo(tmp_path))
    assert result.returncode == 0, result.stderr
    targets = json.loads(result.stdout)["target"]
    assert targets.keys() == {"app", "fuseki", "sandbox", "jobs-init"}
    for target in targets.values():
        assert target["context"]
        assert not [tag for tag in target.get("tags", []) if "ghcr.io" in tag]


@pytest.mark.parametrize("source", ["packaged", "clone"])
def test_logs_are_capped(compose: None, tmp_path: Path, source: str) -> None:
    """Every service's log has a size limit, which `.env` can change, with the packaged file and with the repo's (#384).

    An override file can choose another driver, which gets none of the limits' options: Docker would refuse them.
    """
    files: list[Path] = []
    if source == "packaged":
        project = deployment(tmp_path, "")
        files = [PACKAGED]
    else:
        project = repo(tmp_path)

    def logging(*more: Path) -> list[dict[str, Any]]:
        """Return each service's `logging`, as resolved, checking that it has one."""
        services = config(project, *files, *more)["services"]
        assert services.keys() == {"app", "fuseki", "sandbox", "jobs-init"}
        return [service["logging"] for service in services.values()]

    def limits(size: str, number: str) -> dict[str, Any]:
        # Strings, as Docker takes only those.
        return {"driver": "json-file", "options": {"max-size": size, "max-file": number}}

    assert logging() == [limits("50m", "5")] * 4
    (project / ".env").write_text("BROWL_LOG_MAX_FILE_SIZE=7m\nBROWL_LOG_MAX_FILES=2\n")
    assert logging() == [limits("7m", "2")] * 4
    override = project / "docker-compose.override.yml"
    services = "".join(f"  {name}:\n    logging:\n      driver: journald\n" for name in images(""))
    override.write_text(f"services:\n{services}")
    # `browl up` names the override file; Compose finds it itself beside the repo's file.
    assert logging(*([override] if files else [])) == [{"driver": "journald"}] * 4


def test_fuseki_logs_queries_by_name(compose: None, tmp_path: Path) -> None:
    """Fuseki logs queries by name unless `FUSEKI_LOG_QUERIES` in `.env` says otherwise."""
    project = deployment(tmp_path, "")
    assert config(project, PACKAGED)["services"]["fuseki"]["environment"]["FUSEKI_LOG_QUERIES"] == "names"
    (project / ".env").write_text("FUSEKI_LOG_QUERIES=full\n")
    assert config(project, PACKAGED)["services"]["fuseki"]["environment"]["FUSEKI_LOG_QUERIES"] == "full"


def test_sandbox_is_defined_once(compose: None, tmp_path: Path) -> None:
    """Only the packaged file defines the sandbox beyond its image, build or restart policy: a security boundary.

    The compose files are the tracked YAML files with top-level `services`, read as written, without interpolation.
    The demo's (`browl/deploy/demo.yml`) changes only the restart policy, which doesn't touch it.
    """
    tracked = subprocess.run(
        ["git", "ls-files", "*.yml", "*.yaml"], cwd=ROOT, check=True, capture_output=True, text=True
    ).stdout.split()
    compose_files = [name for name in tracked if re.search(r"^services:", (ROOT / name).read_text(), re.MULTILINE)]
    assert {"docker/build.yml", PACKAGED_NAME} <= set(compose_files)
    defining = set()
    for name in compose_files:
        options = ["--no-interpolate", "--no-normalize", "--no-path-resolution", "--no-consistency", "--format", "json"]
        command = ["docker", "compose", "-f", str(ROOT / name), "config", *options]
        result = subprocess.run(command, check=False, capture_output=True, text=True, env=environment(), cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        if json.loads(result.stdout)["services"].get("sandbox", {}).keys() - {"image", "build", "restart"}:
            defining.add(name)
    assert defining == {PACKAGED_NAME}


def test_sandbox_writes_only_to_the_outbox(compose: None, tmp_path: Path) -> None:
    """The sandbox mounts the jobs volume read-only but for its outbox, which `jobs-init` makes first (P-64).

    CI's Compose job checks this on the running stack; this catches an edit to the file sooner.
    """
    services = config(tmp_path, PACKAGED)["services"]
    sandbox, jobs_init = services["sandbox"], services["jobs-init"]
    assert [volume for volume in sandbox["volumes"] if volume["source"] == "jobs"] == [
        {"type": "volume", "source": "jobs", "target": "/data/uploads", "read_only": True},
        {"type": "volume", "source": "jobs", "target": "/data/uploads/outbox", "volume": {"subpath": "outbox"}},
    ]
    assert sandbox["command"] == ["python", "-m", "browl.sandbox", "/sandbox/runner.sock", "/data/uploads"]
    assert sandbox["depends_on"]["jobs-init"]["condition"] == "service_completed_successfully"
    assert jobs_init["command"] == ["mkdir", "-p", "/data/uploads/outbox"]
    confinement = {
        "network_mode": "none",
        "user": "10001:10001",
        "read_only": True,
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
    }
    for service in (sandbox, jobs_init):
        assert {key: service.get(key) for key in confinement} == confinement


def test_fuseki_is_only_on_an_internal_network(compose: None, tmp_path: Path) -> None:
    """Fuseki shares only an internal network, with the app, so it reaches nothing outside (DESIGN.md §2.4).

    The app is on the default network too, for its port and imports. CI's Compose job checks the running stack.
    """
    resolved = config(tmp_path, PACKAGED)
    services = resolved["services"]
    assert services["fuseki"]["networks"].keys() == {"fuseki"}
    assert services["app"]["networks"].keys() == {"default", "fuseki"}
    assert resolved["networks"]["fuseki"]["internal"] is True
    assert not resolved["networks"]["default"].get("internal")
