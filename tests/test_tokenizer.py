"""Tests for the tokenizer of names and texts (P-88)."""

import random
import sys

import pytest

from browl.names import fold
from browl.tokenizer import cased_words, tokenize, words

EVERY_CHAR = [chr(code) for code in range(sys.maxunicode + 1) if not 0xD800 <= code <= 0xDFFF]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Left  lung", ["left", "lung"]),
        ("T-cell", ["t", "cell"]),
        ("and/or", ["and", "or"]),
        ("CD4-", ["cd4", "-"]),
        ("CD4- cell", ["cd4", "-", "cell"]),
        ("the cell - death", ["the", "cell", "-", "death"]),
        ("-like", ["-", "like"]),
        ("(-)-menthol", ["(", "-", ")", "menthol"]),
        ("a--b", ["a", "-", "b"]),
        ("T\u2010cell T\u2011cell T\u2013cell T\u2212cell", ["t", "cell"] * 4),
        ("the cell\u2014death", ["the", "cell", "\u2014", "death"]),
        ("the cell. Death", ["the", "cell", ".", "death"]),
        ("Crohn\u2019s Crohn\u2018s Crohn\u02bcs Crohn's", ["crohn", "'", "s"] * 4),
        ("HP:0001250 HP_0001250", ["hp", ":", "0001250"] * 2),
        ("H2O", ["h2o"]),
        ("cœur Âge", ["cœur", "age"]),
        ("", []),
        (" \n", []),
    ],
)
def test_words(text: str, expected: list[str]) -> None:
    """Check what separates words, and what's a token of its own."""
    assert words(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param(
            "a \U0001d400b \U0001f600 c", [("a", 0, 1), ("ab", 2, 4), ("\U0001f600", 5, 6), ("c", 7, 8)], id="astral"
        ),
        pytest.param("Straße x", [("strasse", 0, 6), ("x", 7, 8)], id="longer"),
        pytest.param("cafe\u0301 x", [("cafe", 0, 5), ("x", 6, 7)], id="shorter, by a combining mark"),
        pytest.param("x cafe\u0301", [("x", 0, 1), ("cafe", 2, 7)], id="a combining mark last"),
        pytest.param("caf\u00e9-x", [("cafe", 0, 4), ("x", 5, 6)], id="accented"),
        pytest.param("ﬁn x", [("fin", 0, 2), ("x", 3, 4)], id="ligature"),
        pytest.param("½ x", [("1", 0, 1), ("\u2044", 0, 1), ("2", 0, 1), ("x", 2, 3)], id="several from one"),
    ],
)
def test_spans(text: str, expected: list[tuple[str, int, int]]) -> None:
    """Check that spans are in the text as given, though folding it changes its length."""
    assert [tuple(token) for token in tokenize(text)] == expected


@pytest.mark.parametrize("text", ["T-cell", "CD4-", "Crohn\u2019s", "HP_0001250", "Caf\u00e9 \u2160"])
def test_cased_words(text: str) -> None:
    """Check that tokens with their case kept are otherwise the same."""
    cased = cased_words(text)
    assert cased != words(text)
    assert [word.lower() for word in cased] == words(text)


def test_fold_by_character() -> None:
    """Check that folding a text folds each of its characters, as the spans assume, whatever its neighbors."""
    chars = random.Random(1).sample(EVERY_CHAR, len(EVERY_CHAR))
    for text in ("".join(EVERY_CHAR), "".join(chars)):
        assert fold(text) == "".join(fold(char) for char in text)


def test_words_are_tokens() -> None:
    """Check that names and texts have the same tokens, which are never empty and have no space."""
    chars = [*random.Random(2).sample(EVERY_CHAR, 20_000), *(" -/'eT4\u0301" * 2_500)]
    random.Random(3).shuffle(chars)
    text = "".join(chars)
    tokens = words(text)
    assert tokens == [token.text for token in tokenize(text)]
    assert all(token and not any(char.isspace() for char in token) for token in tokens)
