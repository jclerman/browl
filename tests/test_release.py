"""Tests for the release workflow's scripts, and the grammar of release tags they share with pyproject.toml."""

import re
import subprocess
import tomllib
from pathlib import Path

import pytest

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
    assert grep_grammar("RELEASE_TAG", list(TAGS)) == [name for name, accepted in TAGS.items() if accepted]
    assert grep_grammar("FINAL_TAG", list(TAGS)) == [
        name for name, match in matches.items() if match and match["stage"] is None
    ]


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Return a git repository with one commit, with scripts/release-tag.sh."""
    isolate_git(monkeypatch)
    (tmp_path / "scripts").mkdir()
    copy_scripts(tmp_path, "release-tag.sh")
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
