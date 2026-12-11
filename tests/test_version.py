"""Tests for browl's version: poetry-dynamic-versioning sets it from git, and scripts/version.sh computes the same."""

import shutil
import subprocess
import tomllib
from collections.abc import Callable
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent


def run(project: Path, *command: str) -> str:
    """Run a command in a project's directory, and return its output, stripped."""
    return subprocess.run(command, cwd=project, check=True, capture_output=True, text=True).stdout.strip()


def plugin_version(project: Path) -> str:
    """Return the version the plugin gives a project, which uses it from the plugins `make install` installed here."""
    return run(project, "poetry", "dynamic-versioning", "show")


def script_version(project: Path) -> str:
    """Return the version scripts/version.sh gives a project."""
    return run(project, "scripts/version.sh")


def test_script_matches_plugin_here() -> None:
    """Check that the script gives this checkout the version the plugin does."""
    assert script_version(ROOT) == plugin_version(ROOT)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Return a git repository with browl's pyproject.toml, the script, and the plugins installed here, and no commits.

    Git is set up from scratch, not from the user's settings, such as commit signing.
    """
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "browl tests")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "tests@example.org")
    shutil.copy(ROOT / "pyproject.toml", tmp_path)
    (tmp_path / "scripts").mkdir()
    shutil.copy(ROOT / "scripts" / "version.sh", tmp_path / "scripts")
    (tmp_path / ".poetry").symlink_to(ROOT / ".poetry")
    run(tmp_path, "git", "init", "--quiet")
    commit(tmp_path)
    return tmp_path


def commit(repo: Path) -> str:
    """Change a tracked file, commit it, and return the commit's short hash, as the versions show it."""
    file = repo / "file.txt"
    file.write_text(file.read_text() + "x" if file.exists() else "x")
    run(repo, "git", "add", "--all", "--", ".", ":!.poetry")
    run(repo, "git", "commit", "--quiet", "--message", "Change")
    return run(repo, "git", "rev-parse", "--short", "HEAD")


def tag(repo: Path, name: str) -> None:
    """Tag the current commit with an annotated tag, as a release is."""
    run(repo, "git", "tag", "--annotate", "--message", name, name)


def no_tag(repo: Path) -> str:
    """Make a second commit with no tag: the plugin counts every commit from 0.0.0."""
    return f"0.0.0.post2.dev0+g{commit(repo)}"


def release(repo: Path) -> str:
    """Tag a commit 0.1.0."""
    tag(repo, "0.1.0")
    return "0.1.0"


def release_dirty(repo: Path) -> str:
    """Tag a commit 0.1.0, then change a tracked file."""
    tag(repo, "0.1.0")
    (repo / "file.txt").write_text("changed")
    return "0.1.0+dirty"


def release_untracked(repo: Path) -> str:
    """Tag a commit 0.1.0, then add an untracked file, which doesn't make it dirty."""
    tag(repo, "0.1.0")
    (repo / ".python-version").write_text("3.12")
    return "0.1.0"


def after_release(repo: Path) -> str:
    """Tag a commit 0.1.0, then make two more, the second after a lightweight tag that isn't a release's."""
    tag(repo, "0.1.0")
    commit(repo)
    run(repo, "git", "tag", "not-a-release")
    return f"0.1.0.post2.dev0+g{commit(repo)}"


def after_release_dirty(repo: Path) -> str:
    """Tag two releases, make a commit after the second, then change a tracked file."""
    tag(repo, "0.1.0")
    commit(repo)
    tag(repo, "0.2.0")
    version = f"0.2.0.post1.dev0+g{commit(repo)}.dirty"
    (repo / "file.txt").write_text("changed")
    return version


@pytest.mark.parametrize(
    "make_state",
    [no_tag, release, release_dirty, release_untracked, after_release, after_release_dirty],
)
def test_script_matches_plugin(repo: Path, make_state: Callable[[Path], str]) -> None:
    """Check that the script and the plugin give the version expected of a repository's state."""
    expected = make_state(repo)
    assert plugin_version(repo) == expected
    assert script_version(repo) == expected


def test_build_requirements_match_plugins() -> None:
    """Check that the build backend's requirements pin the same plugin versions as Poetry installs.

    poetry.lock doesn't cover either, so each is pinned exactly; if they differed, `pip install .` and `poetry build`
    could compute different versions.
    """
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    plugins = {
        name: spec["version"] if isinstance(spec, dict) else spec
        for name, spec in pyproject["tool"]["poetry"]["requires-plugins"].items()
    }
    requires = pyproject["build-system"]["requires"]
    assert all(spec.startswith("==") for spec in plugins.values())
    assert {f"{name}{spec}" for name, spec in plugins.items()} <= set(requires)
