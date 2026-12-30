"""Tests for choosing among name values."""

import sys
import typing
import unicodedata
from pathlib import Path
from types import SimpleNamespace

import pytest

import browl.names
from browl.names import (
    BUILTIN_PREFIXES,
    MAX_MARKS,
    best_values,
    expand_curie,
    fold,
    language_rank,
    name_property_iris,
    normalize,
    without_accents,
)
from browl.rdf import RDF_LANG_STRING, XSD_STRING, Literal
from browl.settings import UNTAGGED
from tests.helpers import make_settings

DEFAULT = ["en", UNTAGGED]
UNTAGGED_FIRST = ["fr", UNTAGGED, "en-gb", "zh-hant"]


def text(value: str, language: str | None = None) -> Literal:
    """Return a string literal, language-tagged if a language is given."""
    if language is None:
        return Literal(value, XSD_STRING)
    return Literal(value, RDF_LANG_STRING, language)


@pytest.mark.parametrize(
    ("language", "ranking", "expected"),
    [
        ("en", DEFAULT, 0),
        ("EN-GB", DEFAULT, 0),  # case-insensitive, and falls back to `en`
        (None, DEFAULT, 1),
        ("fr", DEFAULT, 0.5),  # unmatched: just before `none`, which is last
        ("en-gb", UNTAGGED_FIRST, 2),
        ("en-us", UNTAGGED_FIRST, 4),  # unmatched, `none` isn't last: after everything
        (None, UNTAGGED_FIRST, 1),
        ("zh-hant-tw", UNTAGGED_FIRST, 3),
        ("fr-x-private", UNTAGGED_FIRST, 0),  # the singleton `x` is dropped with the subtag after it
        ("de", [], 0),
    ],
)
def test_language_rank(language: str | None, ranking: list[str], expected: float) -> None:
    """A tag ranks by its lowercased lookup fallback; an unmatched tag just before a last `none`, else last."""
    assert language_rank(language, ranking) == expected


def test_best_values() -> None:
    """The values of the best language come back, deduplicated and in lexical order."""
    values = [text("b", "en"), text("a", "en-gb"), text("b", "en"), text("z"), text("c", "fr")]
    assert best_values(values, DEFAULT) == ["a", "b"]
    assert best_values([text("z"), text("c", "fr")], DEFAULT) == ["c"]
    assert best_values([text("z"), text("c", "fr")], ["fr", UNTAGGED]) == ["c"]
    assert best_values([text("z"), text("c", "de")], ["fr", UNTAGGED]) == ["c"]
    assert best_values([], DEFAULT) == []


def test_best_values_same_value_in_two_languages() -> None:
    """A value in several languages ranks by its best one."""
    assert best_values([text("x", "fr"), text("x", "en"), text("y", "en")], DEFAULT) == ["x", "y"]


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("rdfs:label", "http://www.w3.org/2000/01/rdf-schema#label"),
        ("ex:name", "http://example.org/name"),
        ("skos:prefLabel", "http://www.w3.org/2004/02/skos/core#prefLabel"),
        ("http://example.org/p", "http://example.org/p"),
        ("urn:x:p", "urn:x:p"),
        ("label", "label"),
    ],
)
def test_expand_curie(name: str, expected: str) -> None:
    """A CURIE with a known prefix is expanded; anything else is left as it is."""
    prefixes = BUILTIN_PREFIXES | {"ex": "http://example.org/", "http": "http://wrong/"}
    assert expand_curie(name, prefixes) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Café", "cafe"),
        ("CAFÉ", "cafe"),  # a combining accent
        ("Straße", "strasse"),  # case folding, not just lowercasing
        ("İstanbul", "istanbul"),  # the dot above, added by folding, is removed too
        ("\ufb01ne \uff12", "fine 2"),  # compatibility forms: a ligature, a full-width digit
        ("餃子", "餃子"),
    ],
)
def test_normalize(text: str, expected: str) -> None:
    """A value is normalized by NFKD, without accents, case folded (§2.6)."""
    assert normalize(text) == expected


@pytest.mark.parametrize("text", ["", "  ", "abc ", "A\tB\n", "\x00\x1f\x7f", " \t" + "".join(map(chr, range(128)))])
def test_normalize_ascii(text: str) -> None:
    """ASCII text, which `normalize` takes a short cut for, is normalized as it is followed by a non-ASCII character."""
    assert normalize(text) + "e" == normalize(text + "é")


def longest_marks(text: str) -> int:
    """Return how many combining characters a text in NFKD has in a row, at most: what normalizing it sorts at once."""
    longest = run = 0
    for char in unicodedata.normalize("NFKD", text):
        run = run + 1 if unicodedata.combining(char) else 0
        longest = max(longest, run)
    return longest


@pytest.mark.parametrize(
    "marks",
    ["\u0301", "\u0f73", "\u0301\u0316", "\u0345\u0301", "\uff9e\u0316", "\uff9e\uff9f", "\u0903\u0f73\u0316"],
    ids=["acute", "class 0", "two classes", "folds to a letter", "a letter", "letters", "spacing"],
)
def test_many_marks(marks: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that long runs of marks are cut before they're normalized, which takes quadratic time."""
    given: list[str] = []

    def normalize_noted(form: typing.Literal["NFKD"], text: str) -> str:
        given.append(text)
        return unicodedata.normalize(form, text)

    noted = SimpleNamespace(normalize=normalize_noted, combining=unicodedata.combining)
    monkeypatch.setattr(browl.names, "unicodedata", noted)
    text = f"x{marks * 500} y{marks * 500}z"
    fold(text)
    without_accents(text)
    assert len(given) == 3  # twice to fold
    assert max(map(longest_marks, given)) <= 2 * MAX_MARKS  # a mark decomposes to two at most (`test_every_mark_cut`)


def test_marks_kept() -> None:
    """Check that only what's past `MAX_MARKS` in a row is cut, so that no real name changes: shown by spacing marks."""
    kept = "\u0915" + "\u0903" * MAX_MARKS
    assert fold(kept) == without_accents(kept) == kept
    assert fold(f"{kept}\u0903\u0903 {kept}\u0903x") == f"{kept} {kept}x"


def test_every_mark_cut() -> None:
    """Check that every character that can lengthen a run normalization sorts is one that's cut, and case adds none."""
    for char in map(chr, range(sys.maxunicode + 1)):
        decomposed = unicodedata.normalize("NFKD", char)
        combining = [unicodedata.combining(each) > 0 for each in decomposed]
        if combining[0] or unicodedata.category(char).startswith("M"):
            assert sum(combining) <= 2, hex(ord(char))
            assert browl.names._LONG_MARKS.fullmatch(char * (MAX_MARKS + 1)), hex(ord(char))
        folded = [unicodedata.combining(each.casefold()[0]) > 0 for each in decomposed]
        assert all(was or not now for was, now in zip(combining, folded, strict=True)), hex(ord(char))


def test_name_property_iris(data_dir: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Name properties are expanded with the built-in and configured prefixes; repeats and non-IRIs are left out."""
    settings = make_settings(
        {
            "NAME_PROPERTIES": ["skos:prefLabel", "ex:name", "http://example.org/name", "rdfs:label", "_nope:label"],
            "EXTRA_PREFIXES": {"ex": "http://example.org/"},
        }
    )
    assert name_property_iris(settings) == [
        "http://www.w3.org/2004/02/skos/core#prefLabel",
        "http://example.org/name",
        "http://www.w3.org/2000/01/rdf-schema#label",
    ]
    assert "The property '_nope:label' isn't an IRI or a known CURIE" in caplog.text
