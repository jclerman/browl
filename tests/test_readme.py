"""Tests for the README's links, which are absolute so they work on PyPI, where lychee's offline check skips them."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
README = (ROOT / "README.md").read_text()
# A Markdown link or image's target: inline, [text](target), the text maybe across lines; or a reference's definition,
# [label]: target. markdownlint checks that each reference is defined.
LINK = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)\)|^\[[^\]]+\]: (\S+)", re.MULTILINE)
# Links into the repo, by the forms the build rewrites `main` in (pyproject.toml, substitution).
REPO_LINK = re.compile(
    r"https://(?:github\.com/jclerman/browl/blob|raw\.githubusercontent\.com/jclerman/browl)/main/([^#]+)(?:#(.+))?"
)
TARGETS = [inline or reference for inline, reference in LINK.findall(README)]
REPO_TARGETS = [
    target
    for target in TARGETS
    if target.startswith(("https://github.com/jclerman/browl/", "https://raw.githubusercontent.com/jclerman/browl/"))
]


def anchor(heading: str) -> str:
    """Return GitHub's anchor for a Markdown heading's text.

    >>> anchor("3. Implementation plan")
    '3-implementation-plan'
    >>> anchor("Using the `published` images")
    'using-the-published-images'
    """
    return re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-")


def test_links_are_absolute() -> None:
    """Check that every link is absolute or to a heading in the README, as PyPI can't resolve repo paths."""
    assert TARGETS
    relative = [target for target in TARGETS if not re.match(r"[a-z]+:|#", target)]
    assert relative == []


def test_repo_links_use_main() -> None:
    """Check that the links into the repo are of the forms in which the build pins `main` to the release's tag."""
    assert REPO_TARGETS
    others = [
        target
        for target in REPO_TARGETS
        if target != "https://github.com/jclerman/browl" and not REPO_LINK.fullmatch(target)
    ]
    assert others == []


@pytest.mark.parametrize("target", [target for target in REPO_TARGETS if REPO_LINK.fullmatch(target)])
def test_repo_link_exists(target: str) -> None:
    """Check that a link's file exists in the checkout, and its #anchor is a heading there."""
    match = REPO_LINK.fullmatch(target)
    assert match
    path, fragment = ROOT / match[1], match[2]
    assert path.is_file()
    if fragment:
        headings = re.findall(r"^#+ (.+)$", path.read_text(), re.MULTILINE)
        assert fragment in {anchor(heading) for heading in headings}
