"""Tests for the README's links, which are absolute so they work on PyPI, where lychee's offline check skips them."""

import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
README = (ROOT / "README.md").read_text()
# A link or image's target: inline, [text](target "title"), the text maybe across lines; a reference's definition,
# [label]: target, which markdownlint checks each reference has; or an HTML src or href.
LINK = re.compile(
    r"""!?\[[^\]]*\]\(([^)\s]+)(?:\s+"[^"]*")?\)|^\[[^\]]+\]:\s+(\S+)|\b(?:src|href)=["']([^"']+)""", re.MULTILINE
)
TARGETS = ["".join(groups) for groups in LINK.findall(README)]
# The repo's files: the build pins those on `main` to the release's tag (pyproject.toml, substitution). Links to other
# pages of the repo, such as its issues, are left alone.
FILE_LINK = re.compile(
    r"https://(?:github\.com/jclerman/browl/(?:blob|tree)|raw\.githubusercontent\.com/jclerman/browl)/"
)
PINNABLE = re.compile(FILE_LINK.pattern + r"main/([^#]+)(?:#(.+))?")
FILE_TARGETS = [target for target in TARGETS if FILE_LINK.match(target)]


def anchor(heading: str) -> str:
    """Return GitHub's anchor for a Markdown heading's text.

    >>> anchor("3. Implementation plan")
    '3-implementation-plan'
    >>> anchor("Using the `published` images")
    'using-the-published-images'
    """
    return re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-")


def headings(markdown: str) -> list[str]:
    r"""Return the text of a Markdown document's headings, leaving out fenced code blocks' comments.

    >>> headings("# A\n```sh\n# not a heading\n```\n## B")
    ['A', 'B']
    """
    prose = re.sub(r"^(```|~~~).*?^\1", "", markdown, flags=re.MULTILINE | re.DOTALL)
    return re.findall(r"^#+ (.+)$", prose, re.MULTILINE)


def test_links_are_absolute() -> None:
    """Check that every link is absolute or to a heading in the README, as PyPI can't resolve repo paths."""
    assert TARGETS
    relative = [target for target in TARGETS if not re.match(r"[a-z]+:|#", target)]
    assert relative == []


def test_file_links_use_main() -> None:
    """Check that the links to the repo's files are on `main`, and to blobs or raw files: those the build pins.

    It doesn't rewrite `tree/` links.
    """
    assert FILE_TARGETS
    others = [target for target in FILE_TARGETS if not PINNABLE.fullmatch(target) or "/tree/" in target]
    assert others == []


def test_build_pins_every_file_link() -> None:
    """Check that pyproject.toml's substitution patterns, as the plugin applies them, leave no link on `main`."""
    with (ROOT / "pyproject.toml").open("rb") as file:
        folders = tomllib.load(file)["tool"]["poetry-dynamic-versioning"]["substitution"]["folders"]
    (patterns,) = [folder["patterns"] for folder in folders if folder["files"] == ["README.md"]]
    pinned = README
    for pattern in patterns:
        pinned = re.sub(pattern, r"\g<1>1.2.3\g<2>", pinned)
    assert [target for target in FILE_TARGETS if target.replace("/main/", "/1.2.3/", 1) not in pinned] == []


@pytest.mark.parametrize("target", [target for target in FILE_TARGETS if PINNABLE.fullmatch(target)])
def test_file_link_exists(target: str) -> None:
    """Check that a link's file exists in the checkout, and its #anchor is a heading there."""
    match = PINNABLE.fullmatch(target)
    assert match
    path, fragment = ROOT / match[1], match[2]
    assert path.is_file()
    if fragment:
        assert fragment in {anchor(heading) for heading in headings(path.read_text())}
