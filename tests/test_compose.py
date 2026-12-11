"""Tests for the compose files: the packaged one, which runs published images, and the repo's, which builds them.

Both have the same services (DESIGN.md §2.1, O-1).
"""

import json
import os
import shutil
import subprocess
from importlib.resources import files
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import ROOT, skip_or_fail

PACKAGED = ROOT / "browl" / "deploy" / "docker-compose.yml"
DEVELOPMENT = ROOT / "docker-compose.yml"
HARDENING = ("network_mode:", "read_only:", "cap_drop:", "security_opt:", "pids_limit:", "user:")
"""Keys of the sandbox's hardening, which only the packaged file may set."""


@pytest.fixture(scope="session")
def compose() -> None:
    """Skip the test (fail it in CI) if `docker compose`, which `config` needs without a daemon, is missing."""
    if shutil.which("docker") is None or subprocess.run(["docker", "compose", "version"], check=False).returncode:
        skip_or_fail("no `docker compose`")


def config(tmp_path: Path, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
    """Run `docker compose … config --format json` with an empty env file, and no Compose variables but `env`'s."""
    empty = tmp_path / "empty.env"
    empty.touch()
    environment = {name: value for name, value in os.environ.items() if not name.startswith(("COMPOSE_", "BROWL_"))}
    command = ["docker", "compose", *args, "--env-file", str(empty), "config", "--format", "json"]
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


def test_packaged_file_requires_the_tag(compose: None, tmp_path: Path) -> None:
    """Without `BROWL_IMAGE_TAG`, the packaged file fails, saying to set it."""
    result = config(tmp_path, "-f", str(PACKAGED), "--project-directory", str(tmp_path))
    assert result.returncode != 0
    assert "set BROWL_IMAGE_TAG" in result.stderr


def test_development_file_builds_the_same_services(compose: None, tmp_path: Path) -> None:
    """The repo's file, without `BROWL_IMAGE_TAG`, is the packaged file's services, with builds for their images."""
    built = services(config(tmp_path, "-f", str(DEVELOPMENT)))
    tagged = {"BROWL_IMAGE_TAG": "x"}
    published = services(config(tmp_path, "-f", str(PACKAGED), "--project-directory", str(ROOT), **tagged))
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
