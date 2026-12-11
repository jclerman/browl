"""Tests for browl's version: poetry-dynamic-versioning sets it from git, and scripts/version.sh computes the same."""

import shlex
import shutil
import subprocess
import tomllib
from collections.abc import Callable
from pathlib import Path

import pytest
from packaging.version import Version

from tests.conftest import skip_or_fail

ROOT = Path(__file__).parent.parent
PLUGINS = ROOT / ".poetry"
"""The project's Poetry plugins, which `make install` installs."""


def run(project: Path, *command: str) -> str:
    """Run a command in a project's directory, and return its output, stripped; fail with its stderr if it fails."""
    result = subprocess.run(command, cwd=project, check=False, capture_output=True, text=True)
    assert result.returncode == 0, f"`{shlex.join(command)}` failed ({result.returncode}):\n{result.stderr}"
    return result.stdout.strip()


@pytest.fixture(scope="session")
def plugin() -> None:
    """Skip the test (fail it in CI) if Poetry or the versioning plugin, which `make install` installs, is missing."""
    if not shutil.which("poetry"):
        skip_or_fail("no Poetry on PATH")
    if not (PLUGINS / "plugins" / "poetry_dynamic_versioning").is_dir():
        skip_or_fail("no poetry-dynamic-versioning in .poetry/plugins (run `make install`)")


def plugin_version(project: Path) -> str:
    """Return the version the plugin gives a project, whose .poetry links to this checkout's plugins."""
    return run(project, "poetry", "dynamic-versioning", "show")


def script_version(project: Path) -> str:
    """Return the version scripts/version.sh gives a project."""
    return run(project, "scripts/version.sh")


def copy_scripts(project: Path, *names: str) -> None:
    """Copy scripts, and the release tags' grammar they read, to a project's scripts directory."""
    for name in (*names, "tag-grammar.sh"):
        shutil.copy(ROOT / "scripts" / name, project / "scripts")


def test_script_matches_plugin_here(plugin: None) -> None:
    """Check that the script gives this checkout the version the plugin does."""
    assert script_version(ROOT) == plugin_version(ROOT)


def test_make_version_matches_script() -> None:
    """Check that `make version`, which `make up`, `make images` and CI use, prints the script's version."""
    if not shutil.which("make"):
        skip_or_fail("no make on PATH")
    assert run(ROOT, "make", "--silent", "--no-print-directory", "version") == script_version(ROOT)


def test_script_falls_back_outside_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that outside a git checkout the script prints the images' default version, and warns, but succeeds."""
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.resolve().parent))
    (tmp_path / "scripts").mkdir()
    copy_scripts(tmp_path, "version.sh")
    result = subprocess.run(["scripts/version.sh"], cwd=tmp_path, check=False, capture_output=True, text=True)
    assert (result.returncode, result.stdout) == (0, "0.0.0+unknown\n")
    assert "not in a usable git checkout" in result.stderr


def isolate_git(monkeypatch: pytest.MonkeyPatch) -> None:
    """Set git up from scratch, not from the user's settings, such as commit signing."""
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "browl tests")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "tests@example.org")


@pytest.fixture
def repo(plugin: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Return a git repository with one commit: browl's pyproject.toml and the script, and a link to the plugins."""
    isolate_git(monkeypatch)
    project = tmp_path / "repo"
    (project / "scripts").mkdir(parents=True)
    shutil.copy(ROOT / "pyproject.toml", project)
    copy_scripts(project, "version.sh")
    (project / ".poetry").symlink_to(PLUGINS)
    run(project, "git", "init", "--quiet", "--initial-branch=main")
    run(project, "git", "add", "pyproject.toml", "scripts")
    commit(project)
    return project


def commit(repo: Path, name: str = "file.txt") -> str:
    """Change a tracked file, commit it, and return the commit's short hash, as the versions show it."""
    file = repo / name
    file.write_text(file.read_text() + "x" if file.exists() else "x")
    run(repo, "git", "add", name)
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


def rc_after_release(repo: Path) -> str:
    """Tag a commit 0.1.0, then the next 0.2.0rc1, then make a commit: it counts from the pre-release."""
    tag(repo, "0.1.0")
    commit(repo)
    tag(repo, "0.2.0rc1")
    return f"0.2.0rc1.post1.dev0+g{commit(repo)}"


def rc_dirty(repo: Path) -> str:
    """Tag a commit 0.2.0rc1, then change a tracked file."""
    tag(repo, "0.2.0rc1")
    (repo / "file.txt").write_text("changed")
    return "0.2.0rc1+dirty"


def after_rc_dirty(repo: Path) -> str:
    """Tag a commit 0.2.0rc1, make a commit, then change a tracked file."""
    tag(repo, "0.2.0rc1")
    version = f"0.2.0rc1.post1.dev0+g{commit(repo)}.dirty"
    (repo / "file.txt").write_text("changed")
    return version


def rc_and_release(repo: Path) -> str:
    """Tag a commit 0.1.0, then the next both 0.2.0rc1 (annotated) and 0.2.0 (lightweight)."""
    tag(repo, "0.1.0")
    commit(repo)
    tag(repo, "0.2.0rc1")
    run(repo, "git", "tag", "0.2.0")
    return "0.2.0"


def rc_then_release(repo: Path) -> str:
    """Tag a commit 0.2.0rc1, a later one 0.2.0, then make a commit: the final sorts above its pre-releases."""
    tag(repo, "0.2.0rc1")
    commit(repo)
    tag(repo, "0.2.0")
    return f"0.2.0.post1.dev0+g{commit(repo)}"


def rc10_after_rc2(repo: Path) -> str:
    """Tag a commit 0.2.0rc2, a later one 0.2.0rc10: revisions sort as numbers, not text."""
    tag(repo, "0.2.0rc2")
    commit(repo)
    tag(repo, "0.2.0rc10")
    return "0.2.0rc10"


def stages_merged(repo: Path) -> str:
    """Tag 0.2.0a1, then 0.2.0rc1 on main and 0.2.0b1 on a branch merged later: a < b < rc, whatever the history."""
    tag(repo, "0.2.0a1")
    run(repo, "git", "switch", "--quiet", "--create", "beta")
    commit(repo, "beta.txt")
    tag(repo, "0.2.0b1")
    run(repo, "git", "switch", "--quiet", "main")
    commit(repo)
    tag(repo, "0.2.0rc1")
    run(repo, "git", "merge", "--quiet", "--no-edit", "beta")
    # The two commits after 0.2.0rc1, the branch's and the merge.
    return f"0.2.0rc1.post2.dev0+g{run(repo, 'git', 'rev-parse', '--short', 'HEAD')}"


def hotfix_merged(repo: Path) -> str:
    """Tag 0.1.0, then 0.1.1 on a hotfix branch and 0.2.0 on main, then merge the hotfix.

    With two more commits on main, 0.1.1 is the tag `git describe` would pick, but the highest counts.
    """
    tag(repo, "0.1.0")
    run(repo, "git", "switch", "--quiet", "--create", "hotfix")
    commit(repo, "hotfix.txt")
    tag(repo, "0.1.1")
    run(repo, "git", "switch", "--quiet", "main")
    commit(repo)
    tag(repo, "0.2.0")
    commit(repo)
    commit(repo)
    run(repo, "git", "merge", "--quiet", "--no-edit", "hotfix")
    # The two commits after 0.2.0, the hotfix's and the merge.
    return f"0.2.0.post4.dev0+g{run(repo, 'git', 'rev-parse', '--short', 'HEAD')}"


@pytest.mark.parametrize(
    "make_state",
    [
        no_tag,
        release,
        release_dirty,
        release_untracked,
        after_release,
        after_release_dirty,
        rc_after_release,
        rc_dirty,
        after_rc_dirty,
        rc_and_release,
        rc_then_release,
        rc10_after_rc2,
        stages_merged,
        hotfix_merged,
    ],
)
def test_script_matches_plugin(repo: Path, make_state: Callable[[Path], str]) -> None:
    """Check that the script and the plugin give the version expected of a repository's state."""
    expected = make_state(repo)
    assert plugin_version(repo) == expected
    assert script_version(repo) == expected


@pytest.mark.parametrize(
    "name", ["v0.2.0", "0.2.0rc01", "0.2.0c1", "0.2.0-rc1", "0.2.0.dev1", "0.2.0RC1", "0.2.0rc", "01.2.0", "0.02.0"]
)
def test_script_and_plugin_skip_other_tags(repo: Path, name: str) -> None:
    """Check that the script and the plugin skip a tag that isn't a release's, though higher than the last release."""
    tag(repo, "0.1.0")
    commit(repo)
    tag(repo, name)
    expected = f"0.1.0.post2.dev0+g{commit(repo)}"
    assert plugin_version(repo) == expected
    assert script_version(repo) == expected


def test_after_release_sorts_after_it(repo: Path) -> None:
    """Check that a commit after a release gets a version that sorts after the release's (#238)."""
    after_release(repo)
    assert Version(script_version(repo)) > Version("0.1.0")


def test_after_rc_sorts_between_it_and_release(repo: Path) -> None:
    """Check that a commit after a pre-release gets a version between the pre-release's and the release's."""
    rc_after_release(repo)
    assert Version("0.2.0rc1") < Version(script_version(repo)) < Version("0.2.0")


def test_worktree(repo: Path) -> None:
    """Check that a worktree with changes gets its own commit's version, dirty, from the script and the plugin."""
    tag(repo, "0.1.0")
    worktree = repo.parent / "worktree"
    run(repo, "git", "worktree", "add", "--quiet", "-b", "feature", str(worktree))
    (worktree / ".poetry").symlink_to(PLUGINS)
    expected = f"0.1.0.post1.dev0+g{commit(worktree)}.dirty"
    (worktree / "file.txt").write_text("changed")
    assert plugin_version(worktree) == expected
    assert script_version(worktree) == expected
    assert script_version(repo) == "0.1.0"


def test_build_requirements_match_plugins() -> None:
    """Check that the build backend's requirements pin the plugin version Poetry installs.

    poetry.lock doesn't cover either, so each is pinned exactly; if they differed, `pip install .` and `poetry build`
    could compute different versions.
    """
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    spec = pyproject["tool"]["poetry"]["requires-plugins"]["poetry-dynamic-versioning"]["version"]
    assert spec.startswith("==")
    assert f"poetry-dynamic-versioning{spec}" in pyproject["build-system"]["requires"]
