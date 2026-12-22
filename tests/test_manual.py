"""Tests that the manual (docs/manual/) and its assets keep up with the code."""

import os
import re
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from fastapi import FastAPI

from browl.api_tokens import TokenStore
from browl.enums import Role, TokenType
from browl.precache import header
from browl.precache.stage import HOOKS
from browl.settings import Settings
from tests.helpers import AUTH_ON, SEED_ADMIN, OwnServer, make_app

OPERATOR = Path(__file__).resolve().parent.parent / "docs" / "manual" / "operator.md"
ADMIN = OPERATOR.with_name("admin.md")

REBUILD = re.compile(r"A change to (.*?) makes the app rebuild its derived data", re.DOTALL)
"""The operator manual's sentence naming the settings whose change makes the app rebuild its derived data."""


def test_every_setting_is_documented() -> None:
    """Every setting is named in the operator manual, as its environment variable."""
    text = OPERATOR.read_text()
    assert [name.upper() for name in Settings.model_fields if f"`{name.upper()}`" not in text] == []


def test_rebuild_settings_are_documented() -> None:
    """The operator manual names exactly the settings the derived database's build keys cover."""
    match = REBUILD.search(OPERATOR.read_text())
    assert match, "the operator manual has no sentence on the settings that trigger a rebuild"
    named = set(re.findall(r"`([A-Z_]+)`", match.group(1)))
    declared = header.SETTINGS.union(*(hook.settings for hook in HOOKS))
    assert named == {name.upper() for name in declared}


def test_small_wordmark_is_a_copy() -> None:
    """The documents' small wordmark is the app's wordmark, differing only in its size."""
    root = OPERATOR.parents[2]
    full = (root / "browl" / "static" / "browl-wordmark.svg").read_text()
    small = (root / "docs" / "icon" / "browl-wordmark-small.svg").read_text()
    assert small == full.replace('width="390" height="162"', 'width="240" height="100"', 1)


def test_example_script(live_server: Callable[[FastAPI], OwnServer], data_dir: Path, tmp_path: Path) -> None:
    """The admin manual's script works as printed, but for the site's address, whether or not they're a user already."""
    server = live_server(make_app(settings=AUTH_ON))
    store: TokenStore = server.app.state.api_tokens
    mine, _ = store.create(SEED_ADMIN, "script", TokenType.READ_WRITE, datetime.now(UTC))
    [code] = re.findall(r"```python\n(.*?)```", ADMIN.read_text(), re.DOTALL)
    script = tmp_path / "give_token.py"
    script.write_text(code.replace("https://your.site", server.url))

    def run(label: str) -> subprocess.CompletedProcess[str]:
        command = [sys.executable, str(script), "a+b@example.org", label]
        env = os.environ | {"BROWL_TOKEN": mine}
        return subprocess.run(command, env=env, capture_output=True, text=True, check=False)

    for label in ("laptop", "desk"):  # added, then there already
        found = store.find(run(label).stdout.strip())
        assert found is not None and (found[0].owner, found[0].label, found[1]) == ("a+b@example.org", label, Role.USER)
    refused = run("desk")
    assert refused.returncode == 1 and "users/tokens: 409" in refused.stderr
