"""Tests for the release workflow's scripts, and the grammar of release tags they share with pyproject.toml."""

import json
import os
import re
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

from browl import cli
from tests.conftest import skip_or_fail
from tests.test_version import ROOT, commit, copy_scripts, isolate_git, run, tag

TAGS = {
    "0.0.0": True,
    "0.2.0": True,
    "1.10.100": True,
    "0.2.0a0": True,
    "0.2.0b1": True,
    "0.2.0rc1": True,
    "0.2.0rc10": True,
    "v0.2.0": False,
    "01.2.0": False,
    "0.02.0": False,
    "0.2.00": False,
    "0.2": False,
    "0.2.0.1": False,
    "0.2.0rc01": False,
    "0.2.0c1": False,
    "0.2.0-rc1": False,
    "0.2.0.dev1": False,
    "0.2.0RC1": False,
    "0.2.0rc": False,
    "0.2.0post1": False,
}
"""Tags, and whether each is a release's."""


def grep_grammar(name: str, tags: list[str]) -> list[str]:
    """Return the tags that match one of scripts/tag-grammar.sh's expressions, as the scripts match them."""
    script = f'. scripts/tag-grammar.sh && grep -Ex "${name}" || true'
    result = subprocess.run(
        ["sh", "-c", script], cwd=ROOT, input="\n".join(tags) + "\n", check=True, capture_output=True, text=True
    )
    return result.stdout.split()


def test_grammar_matches_pyproject() -> None:
    """Check that the scripts' grammar and the plugin's pattern in pyproject.toml accept the same tags."""
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    pattern = re.compile(pyproject["tool"]["poetry-dynamic-versioning"]["pattern"])
    matches = {name: pattern.search(name) for name in TAGS}
    assert {name: bool(match) for name, match in matches.items()} == TAGS
    assert {name: bool(cli.RELEASE.fullmatch(name)) for name in TAGS} == TAGS
    assert grep_grammar("RELEASE_TAG", list(TAGS)) == [name for name, accepted in TAGS.items() if accepted]
    assert grep_grammar("FINAL_TAG", list(TAGS)) == [
        name for name, match in matches.items() if match and match["stage"] is None
    ]


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Return a git repository with one commit, with scripts/release-tag.sh and scripts/release-commit.sh."""
    isolate_git(monkeypatch)
    (tmp_path / "scripts").mkdir()
    copy_scripts(tmp_path, "release-tag.sh", "release-commit.sh")
    run(tmp_path, "git", "init", "--quiet", "--initial-branch=main")
    commit(tmp_path)
    return tmp_path


def release_tag(checkout: Path, name: str, prerelease: str) -> subprocess.CompletedProcess[str]:
    """Run scripts/release-tag.sh for a release's tag and pre-release flag."""
    command = ["scripts/release-tag.sh", name, prerelease]
    return subprocess.run(command, cwd=checkout, check=False, capture_output=True, text=True)


@pytest.mark.parametrize(
    ("tags", "prerelease", "latest"),
    [
        pytest.param(["0.1.0"], "false", "true", id="first"),
        pytest.param(["0.1.0", "0.2.0"], "false", "true", id="highest"),
        pytest.param(["0.1.0", "0.2.0", "0.1.1"], "false", "false", id="hotfix"),
        pytest.param(["0.9.0", "0.10.0"], "false", "true", id="numeric"),
        pytest.param(["0.1.0", "0.2.0rc1"], "true", "false", id="rc"),
        pytest.param(["0.1.0", "0.3.0rc1", "0.2.0"], "false", "true", id="below-rc"),
    ],
)
def test_release_tag_latest(checkout: Path, tags: list[str], prerelease: str, latest: str) -> None:
    """Check that the images of a release, its tag the last of tags, get `latest` just when it's the highest final."""
    for name in tags:
        tag(checkout, name)
    result = release_tag(checkout, tags[-1], prerelease)
    assert (result.returncode, result.stdout) == (0, f"latest={latest}\n")


@pytest.mark.parametrize(
    ("name", "prerelease", "error"),
    [
        ("0.2.0", "true", "doesn't match its tag"),
        ("0.2.0rc1", "false", "doesn't match its tag"),
        ("0.2.0", "", "doesn't match its tag"),
        ("v0.2.0", "false", "isn't a release tag"),
        ("0.2.0rc01", "true", "isn't a release tag"),
        ("01.2.0", "false", "isn't a release tag"),
        ("0.2.0\n0.2.0", "false", "isn't a release tag"),
    ],
)
def test_release_tag_refuses(checkout: Path, name: str, prerelease: str, error: str) -> None:
    """Check that a release whose tag isn't a release's, or whose pre-release flag doesn't match it, fails."""
    tag(checkout, "0.1.0")
    result = release_tag(checkout, name, prerelease)
    assert (result.returncode, result.stdout) == (1, "")
    assert error in result.stderr


def release_commit(checkout: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run scripts/release-commit.sh."""
    command = ["scripts/release-commit.sh", *args]
    return subprocess.run(command, cwd=checkout, check=False, capture_output=True, text=True)


@pytest.mark.parametrize(
    ("branches", "on"),
    [
        pytest.param(["main"], "origin/main", id="main"),
        pytest.param(["hotfix/0.1"], "origin/hotfix/0.1", id="hotfix-branch"),
        pytest.param(["feature"], None, id="other-branch"),
        pytest.param(["hotfix-0.1"], None, id="hotfix-prefix"),
        pytest.param([], None, id="none"),
    ],
)
def test_release_commit(checkout: Path, branches: list[str], on: str | None) -> None:
    """Check that a release's commit, one past origin/main, passes just when a hotfix branch or main has it."""
    base = run(checkout, "git", "rev-parse", "HEAD")
    commit(checkout)
    run(checkout, "git", "update-ref", "refs/remotes/origin/main", base)
    for branch in branches:
        run(checkout, "git", "update-ref", f"refs/remotes/origin/{branch}", "HEAD")
    result = release_commit(checkout)
    if on:
        assert (result.returncode, result.stdout) == (0, f"HEAD is on {on}\n")
    else:
        assert result.returncode == 1
        assert "HEAD isn't on origin/main or an origin/hotfix/* branch" in result.stderr


def test_release_commit_behind_main(checkout: Path) -> None:
    """Check that a commit that main has, though not at its tip, passes, and that one main hasn't fails."""
    base = run(checkout, "git", "rev-parse", "HEAD")
    commit(checkout)
    run(checkout, "git", "update-ref", "refs/remotes/origin/main", "HEAD")
    run(checkout, "git", "checkout", "--quiet", "--detach", base)
    assert release_commit(checkout).returncode == 0
    run(checkout, "git", "update-ref", "refs/remotes/origin/main", base)
    other = commit(checkout)
    assert (release_commit(checkout, other).returncode, release_commit(checkout, base).returncode) == (1, 0)
    assert release_commit(checkout, "a", "b").returncode == 2


APP = "ghcr.io/jclerman/browl"
FUSEKI = "ghcr.io/jclerman/browl-fuseki"
NOT_FOUND = f"ERROR: {APP}:0.2.0: not found"

STUB_DOCKER = """#!/bin/sh
# `docker buildx imagetools inspect [--raw] REF`: prints $IMAGES/REF (/, : and @ as _), else fails with $ERROR.
for ref; do :; done
file=$IMAGES/$(printf %s "$ref" | tr '/:@' '___')
if [ -f "$file" ]; then cat "$file"; else echo "$ERROR" >&2; exit 1; fi
"""


@pytest.fixture
def registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Return the directory of a stub registry's images, which a stub `docker` on PATH reads; empty at first."""
    for tool in ("bash", "jq"):
        if not shutil.which(tool):
            skip_or_fail(f"no {tool} on PATH")
    (tmp_path / "bin").mkdir()
    docker = tmp_path / "bin" / "docker"
    docker.write_text(STUB_DOCKER)
    docker.chmod(0o755)
    images = tmp_path / "images"
    images.mkdir()
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("IMAGES", str(images))
    monkeypatch.setenv("ERROR", NOT_FOUND)
    return images


def push(registry: Path, ref: str, manifests: list[str] | None = None) -> None:
    """Add an image to the stub registry, or with manifests an index of them."""
    content: dict[str, list[dict[str, str]] | dict[str, str]]
    content = {"manifests": [{"digest": digest} for digest in manifests]} if manifests is not None else {"config": {}}
    (registry / re.sub("[/:@]", "_", ref)).write_text(json.dumps(content))


def require_new(*args: str) -> subprocess.CompletedProcess[str]:
    """Run scripts/require-new-images.sh."""
    command = [str(ROOT / "scripts" / "require-new-images.sh"), *args]
    return subprocess.run(command, check=False, capture_output=True, text=True)


@pytest.mark.parametrize(
    "error",
    [
        NOT_FOUND,
        "ERROR: failed to authorize: unexpected status from GET request to https://ghcr.io/token: 403 Forbidden",
        "ERROR: denied: denied",
        "ERROR: unauthorized: authentication required",
    ],
    ids=["not-found", "403", "denied", "unauthorized"],
)
def test_require_new_passes_when_absent(registry: Path, monkeypatch: pytest.MonkeyPatch, error: str) -> None:
    """Check that images the registry says it hasn't got, or denies access to, as GHCR a new package, pass."""
    monkeypatch.setenv("ERROR", error)
    result = require_new(f"{APP}:0.2.0", f"{FUSEKI}:0.2.0")
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"{APP}:0.2.0 doesn't exist yet\n{FUSEKI}:0.2.0 doesn't exist yet\n"


@pytest.mark.parametrize("existing", [APP, FUSEKI])
def test_require_new_fails_when_one_exists(registry: Path, existing: str) -> None:
    """Check that the script fails if either image exists."""
    push(registry, f"{existing}:0.2.0", [])
    result = require_new(f"{APP}:0.2.0", f"{FUSEKI}:0.2.0")
    assert result.returncode == 1
    assert f"{existing}:0.2.0 exists already" in result.stderr


def test_require_new_fails_on_other_errors(registry: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that the script fails if the registry's error doesn't say whether the image exists."""
    monkeypatch.setenv("ERROR", "ERROR: dial tcp: lookup ghcr.io: no such host")
    result = require_new(f"{APP}:0.2.0")
    assert result.returncode == 1
    assert f"Can't tell whether {APP}:0.2.0 exists" in result.stderr
    assert "no such host" in result.stderr
    result = require_new("--allow-same", f"{APP}:0.2.0", "sha256:a")
    assert result.returncode == 1
    assert f"Can't tell whether {APP}:0.2.0 exists" in result.stderr


def test_require_new_usage(registry: Path) -> None:
    """Check that the script needs an image, and with --allow-same an image and a digest."""
    for args in [(), ("--allow-same", f"{APP}:0.2.0")]:
        result = require_new(*args)
        assert result.returncode == 2
        assert "usage:" in result.stderr


def test_allow_same_passes_when_absent(registry: Path) -> None:
    """Check that with --allow-same an image that doesn't exist passes."""
    result = require_new("--allow-same", f"{APP}:0.2.0", "sha256:a", "sha256:r")
    assert (result.returncode, result.stdout) == (0, f"{APP}:0.2.0 doesn't exist yet\n")


@pytest.mark.parametrize(
    ("amd64", "arm64", "tagged", "same"),
    [
        pytest.param([], [], ["sha256:r", "sha256:a"], True, id="images"),
        pytest.param(["sha256:a", "sha256:a-att"], ["sha256:r", "sha256:r-att"], None, True, id="attested"),
        pytest.param([], [], ["sha256:a"], False, id="one-missing"),
        pytest.param([], [], ["sha256:a", "sha256:r", "sha256:x"], False, id="one-more"),
        pytest.param([], [], ["sha256:a", "sha256:x"], False, id="other"),
        pytest.param(
            ["sha256:a", "sha256:a-att"],
            ["sha256:r", "sha256:r-att"],
            ["sha256:a", "sha256:r"],
            False,
            id="attestations-missing",
        ),
    ],
)
def test_allow_same(registry: Path, amd64: list[str], arm64: list[str], tagged: list[str] | None, same: bool) -> None:
    """Check that with --allow-same a tag that exists passes just when it's an index of the images given.

    Each architecture's digest, sha256:a or sha256:r, names an image, or with attestations an index (its manifests).
    The tag's index lists those images, or by default the indexes' manifests.
    """
    for digest, manifests in [("sha256:a", amd64), ("sha256:r", arm64)]:
        push(registry, f"{APP}@{digest}", manifests or None)
    push(registry, f"{APP}:0.2.0", tagged if tagged is not None else amd64 + arm64)
    result = require_new("--allow-same", f"{APP}:0.2.0", "sha256:a", "sha256:r")
    if same:
        assert (result.returncode, result.stdout) == (0, f"{APP}:0.2.0 exists already, with the same images\n")
    else:
        assert result.returncode == 1
        assert f"{APP}:0.2.0 exists already, with other images" in result.stderr


def test_allow_same_fails_for_an_image(registry: Path) -> None:
    """Check that with --allow-same a tag that's an image, not an index of the images given, fails."""
    push(registry, f"{APP}@sha256:a")
    push(registry, f"{APP}:0.2.0")
    result = require_new("--allow-same", f"{APP}:0.2.0", "sha256:a")
    assert result.returncode == 1
    assert "with other images" in result.stderr
