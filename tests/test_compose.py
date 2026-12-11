"""Tests for the compose files: the packaged one, which runs published images, and the repo's, which builds them.

Both have the same services (DESIGN.md §2.1, O-1).
"""

import json
import os
import shutil
import subprocess
import tarfile
import zipfile
from collections.abc import Iterator
from importlib.resources import files
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import ROOT, skip_or_fail
from tests.test_version import PLUGINS, isolate_git, run

PACKAGED = ROOT / "browl" / "deploy" / "docker-compose.yml"
DEVELOPMENT = ROOT / "docker-compose.yml"
HARDENING = ("network_mode:", "read_only:", "cap_drop:", "security_opt:", "pids_limit:", "user:")
"""Keys of the sandbox's hardening, which only the packaged file may set."""
VERSION = "9.8.7"
"""The release the built package is tagged."""


@pytest.fixture(scope="session")
def compose() -> None:
    """Skip the test (fail it in CI) if `docker compose`, which `config` needs without a daemon, is missing."""
    if shutil.which("docker") is None or subprocess.run(["docker", "compose", "version"], check=False).returncode:
        skip_or_fail("no `docker compose`")


def config(tmp_path: Path, *args: str, env_file: bool = True, **env: str) -> subprocess.CompletedProcess[str]:
    """Run `docker compose … config --format json` with no Compose variables but `env`'s.

    With `env_file`, Compose reads an empty env file instead of the project directory's `.env`.
    """
    if env_file:
        empty = tmp_path / "empty.env"
        empty.touch()
        args = (*args, "--env-file", str(empty))
    environment = {name: value for name, value in os.environ.items() if not name.startswith(("COMPOSE_", "BROWL_"))}
    command = ["docker", "compose", *args, "config", "--format", "json"]
    return subprocess.run(command, check=False, capture_output=True, text=True, env=environment | env, cwd=tmp_path)


def services(result: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    """Return the services of a `config` that succeeded."""
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)["services"]


def test_packaged_file_is_in_the_package() -> None:
    """The packaged compose file is package data, which the wheel ships, for the `browl` command (#241)."""
    assert (files("browl") / "deploy" / "docker-compose.yml").is_file()


def test_packaged_file_runs_the_tagged_images(compose: None, tmp_path: Path) -> None:
    """The packaged file pulls the published images tagged `BROWL_IMAGE_TAG`, and builds none."""
    resolved = services(
        config(tmp_path, "-f", str(PACKAGED), "--project-directory", str(tmp_path), BROWL_IMAGE_TAG="1.2.3")
    )
    assert {name: service["image"] for name, service in resolved.items()} == {
        "app": "ghcr.io/jclerman/browl:1.2.3",
        "fuseki": "ghcr.io/jclerman/browl-fuseki:1.2.3",
        "sandbox": "ghcr.io/jclerman/browl:1.2.3",
    }
    assert not any("build" in service for service in resolved.values())


def test_packaged_file_in_git_has_no_release(compose: None, tmp_path: Path) -> None:
    """In git, without `BROWL_IMAGE_TAG`, the images have the placeholder tag that building the package replaces."""
    resolved = services(config(tmp_path, "-f", str(PACKAGED), "--project-directory", str(tmp_path)))
    assert {service["image"] for service in resolved.values()} == {
        "ghcr.io/jclerman/browl:0.0.0",
        "ghcr.io/jclerman/browl-fuseki:0.0.0",
    }


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """Return the directory of the wheel and sdist that `poetry build` makes from browl's files at the tag `VERSION`.

    The project is a git repository of what the build reads: pyproject.toml, its readme and license, the package's
    `__init__.py` and the packaged compose file. Its `.poetry` links to this checkout's plugins.
    """
    if not shutil.which("poetry"):
        skip_or_fail("no Poetry on PATH")
    if not (PLUGINS / "plugins" / "poetry_dynamic_versioning").is_dir():
        skip_or_fail("no poetry-dynamic-versioning in .poetry/plugins (run `make install`)")
    project = tmp_path_factory.mktemp("built") / "repo"
    sources = ["pyproject.toml", "README.md", "LICENSE", "browl/__init__.py", "browl/deploy/docker-compose.yml"]
    for name in sources:
        (project / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / name, project / name)
    (project / ".poetry").symlink_to(PLUGINS)
    with pytest.MonkeyPatch.context() as monkeypatch:
        isolate_git(monkeypatch)
        run(project, "git", "init", "--quiet", "--initial-branch=main")
        run(project, "git", "add", *sources)
        run(project, "git", "commit", "--quiet", "--message", "Release")
        run(project, "git", "tag", "--annotate", "--message", VERSION, VERSION)
        run(project, "poetry", "build", "--output", "dist")
        # The plugin restores the files it rewrote for the build.
        assert run(project, "git", "status", "--porcelain", "--untracked-files=no") == ""
    yield project / "dist"


def packaged_file(built: Path, tmp_path: Path) -> Path:
    """Write the wheel's packaged compose file to `tmp_path`, and return its path."""
    path = tmp_path / "docker-compose.yml"
    with zipfile.ZipFile(built / f"browl-{VERSION}-py3-none-any.whl") as wheel:
        path.write_bytes(wheel.read("browl/deploy/docker-compose.yml"))
    return path


def test_build_writes_the_version_into_the_packaged_file(built: Path, tmp_path: Path) -> None:
    """The wheel's and the sdist's packaged file default the images' tag to the package's version; nothing else changes.

    Their `__init__.py` is git's: browl reads its version from its metadata, so the plugin's default substitution of
    `__version__` mustn't match it.
    """
    image_lines = [line for line in PACKAGED.read_text().splitlines() if "${BROWL_IMAGE_TAG:-0.0.0}" in line]
    assert len(image_lines) == 2
    expected = PACKAGED.read_text().replace("${BROWL_IMAGE_TAG:-0.0.0}", f"${{BROWL_IMAGE_TAG:-{VERSION}}}")
    assert packaged_file(built, tmp_path).read_text() == expected
    with tarfile.open(built / f"browl-{VERSION}.tar.gz") as sdist:
        sdist_file = sdist.extractfile(f"browl-{VERSION}/browl/deploy/docker-compose.yml")
        assert sdist_file is not None
        assert sdist_file.read().decode() == expected
        sdist_init = sdist.extractfile(f"browl-{VERSION}/browl/__init__.py")
        assert sdist_init is not None
        assert sdist_init.read() == (ROOT / "browl" / "__init__.py").read_bytes()
    with zipfile.ZipFile(built / f"browl-{VERSION}-py3-none-any.whl") as wheel:
        assert wheel.read("browl/__init__.py") == (ROOT / "browl" / "__init__.py").read_bytes()


def test_built_packaged_file_runs_its_release(compose: None, built: Path, tmp_path: Path) -> None:
    """The built package's file runs the images of the package's release, unless `BROWL_IMAGE_TAG` names another.

    The tag may come from the project directory's `.env`.
    """
    path = packaged_file(built, tmp_path)
    resolved = services(config(tmp_path, "-f", str(path), "--project-directory", str(tmp_path)))
    assert {name: service["image"] for name, service in resolved.items()} == {
        "app": f"ghcr.io/jclerman/browl:{VERSION}",
        "fuseki": f"ghcr.io/jclerman/browl-fuseki:{VERSION}",
        "sandbox": f"ghcr.io/jclerman/browl:{VERSION}",
    }
    project = tmp_path / "deployment"
    project.mkdir()
    (project / ".env").write_text("BROWL_IMAGE_TAG=1.2.3\n")
    resolved = services(config(tmp_path, "-f", str(path), "--project-directory", str(project), env_file=False))
    assert {service["image"] for service in resolved.values()} == {
        "ghcr.io/jclerman/browl:1.2.3",
        "ghcr.io/jclerman/browl-fuseki:1.2.3",
    }


def test_project_directory_env_configures_the_stack(compose: None, tmp_path: Path) -> None:
    """With `--project-directory`, that directory's `.env` sets the app's settings and the compose file's variables.

    So an operator runs the packaged file, inside the installed package, from a directory of their own.
    """
    project = tmp_path / "deployment"
    project.mkdir()
    (project / ".env").write_text("BASE_URL=http://example.test\nBROWL_PORT=8299\n")
    resolved = services(config(tmp_path, "-f", str(PACKAGED), "--project-directory", str(project), env_file=False))
    assert resolved["app"]["environment"]["BASE_URL"] == "http://example.test"
    assert [port["published"] for port in resolved["app"]["ports"]] == ["8299"]


def test_development_file_builds_the_same_services(compose: None, tmp_path: Path) -> None:
    """The repo's file is the packaged file's services, with builds for their images."""
    built = services(config(tmp_path, "-f", str(DEVELOPMENT)))
    published = services(config(tmp_path, "-f", str(PACKAGED), "--project-directory", str(ROOT)))
    assert built.keys() == published.keys()
    for name, service in built.items():
        assert "build" in service
        # Compose's own image names, which CI's and the release workflow's builds tag.
        assert "image" not in service
        assert {key: value for key, value in service.items() if key != "build"} == {
            key: value for key, value in published[name].items() if key != "image"
        }


def test_sandbox_hardening_is_set_once() -> None:
    """Only the packaged file sets the sandbox's hardening, a security boundary that mustn't drift between copies."""
    tracked = subprocess.run(
        ["git", "ls-files", "*.yml", "*.yaml"], cwd=ROOT, check=True, capture_output=True, text=True
    ).stdout.split()
    setting = {path for path in tracked for key in HARDENING if key in (ROOT / path).read_text()}
    assert setting == {str(PACKAGED.relative_to(ROOT))}
