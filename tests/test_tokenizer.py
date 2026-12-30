"""Tests for the tokenizer of names and texts (P-88)."""

import itertools
import random
import re
import sys
import unicodedata
from collections.abc import Iterator

import pytest

from browl.tokenizer import cased_words, normalize, normalized, tokenize, words
from browl.trie import TokenTrie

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
        ("HP:0001250 HP_0001250 hp\uff1a0001250", ["hp:0001250"] * 3),
        ("MP::1 in_the_left_side_of", ["mp::1", "in:the:left:side:of"]),
        ("Note: heart _heart_ http://x", ["note", ":", "heart", ":", "heart", ":", "http", ":", "/", "x"]),
        ("EC:1.1.1.2 0.5", ["ec:1.1.1.2", "0.5"]),
        ("google.com E.coli U.S.A kegg.compound:C01780", ["google.com", "e.coli", "u.s.a", "kegg.compound:c01780"]),
        ("cervicitis.Then K.Schum.", ["cervicitis", ".", "then", "k", ".", "schum", "."]),
        ("cervicitis.5 HP:0001250.The .5", ["cervicitis", ".", "5", "hp:0001250", ".", "the", ".", "5"]),
        ("a..b 1._2", ["a", ".", ".", "b", "1", ".", ":", "2"]),
        ("cafe\u0301.com x.E\u0301cole 1\u0301.2", ["cafe.com", "x", ".", "ecole", "1.2"]),
        ("\u0915\u092e\u0932\u093e", ["\u0915\u092e\u0932\u093e"]),  # its last character is a vowel sign
        ("H2O", ["h2o"]),
        ("cœur Âge", ["cœur", "age"]),
        ("", []),
        (" \n\x1c", []),
        ("a \u00a8 b", ["a", "b"]),  # folds to a space
        ("a\ufc5e_b \ufc5e", ["a:b"]),  # a letter that folds to a space and marks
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
        pytest.param(
            "\U0001d400_cafe\u0301.x \u00a8 x", [("a:cafe.x", 0, 9), ("x", 12, 13)], id="joined, then dropped"
        ),
        pytest.param("ﬁn x", [("fin", 0, 2), ("x", 3, 4)], id="ligature"),
        pytest.param("½ x", [("1\u20442", 0, 1), ("x", 2, 3)], id="several from one"),
    ],
)
def test_spans(text: str, expected: list[tuple[str, int, int]]) -> None:
    """Check that spans are in the text as given, though folding it changes its length."""
    assert [tuple(token) for token in normalized(tokenize(text))] == expected


@pytest.mark.parametrize("text", ["T-cell", "CD4-", "Crohn\u2019s", "HP_0001250", "E.coli", "Caf\u00e9 \u2160"])
def test_cased_words(text: str) -> None:
    """Check that tokens with their case kept are otherwise the same."""
    cased = cased_words(text)
    assert cased != words(text)
    assert [word.lower() for word in cased] == words(text)


def strings(alphabet: str, longest: int) -> Iterator[str]:
    """Yield every string of these characters, up to a length."""
    for length in range(1, longest + 1):
        yield from map("".join, itertools.product(alphabet, repeat=length))


def inside_runs(text: str) -> set[int]:
    """Return the places within a run of linked words, by the rules of DESIGN.md §3, for ASCII text."""
    inside: set[int] = set()
    spans = [match.span() for match in re.finditer("[A-Za-z0-9]+", text)]
    for start, end in spans:
        inside.update(range(start + 1, end))
    for (_, end), (start, _) in itertools.pairwise(spans):
        before, between, after = text[end - 1], text[end:start], text[start : start + 2]
        if between == ".":
            sentence = after[0].isupper() and after[1:].islower()
            digits = before.isdigit() and after[0].isdigit()
            linked = digits or (before.isalpha() and after[0].isalpha() and not sentence)
        else:
            linked = set(between) <= set(":_")
        if linked:
            inside.update(range(end, start + 1))
    return inside


def test_no_match_within_a_run() -> None:
    """Check on every short text that no name's match starts or ends within linked words, nor splits differently alone.

    Text that isn't ASCII is split by another pattern, so check that it agrees too.
    """
    alphabet = "aB1:._- "
    trie = TokenTrie(TokenTrie.key(name) for name in map(words, strings(alphabet, 3)) if name)
    matched = 0
    for text in strings(alphabet, 5):
        tokens = normalized(tokenize(text))
        texts = [token.text for token in tokens]
        assert words(f"{text} é") == [*texts, "e"], text
        inside = inside_runs(text)
        for start, end, _ in trie.matches(texts):
            span = tokens[start].start, tokens[end - 1].end
            assert inside.isdisjoint(span), (text, span)
            assert words(text[slice(*span)]) == texts[start:end], (text, span)
            matched += 1
    assert matched > 50_000


def test_same_characters() -> None:
    """Check that the rules treat each character as they do the one it's normalized to."""
    texts = {":": "a{}1", ".": "1{}1", "-": "a{}a", "/": "a{}a", "'": "a{}a"}
    seen = dict.fromkeys(texts, 0)
    for char in EVERY_CHAR:
        if (same := normalize(char)) in texts:
            text = texts[same]
            assert words(text.format(char)) == words(text.format(same)), f"U+{ord(char):04X}"
            seen[same] += 1
    assert min(seen.values()) > 1


@pytest.mark.parametrize("text", ["É.a", "a.É", "a.Éa", "é.é", "É:é_É", "é-É"])
def test_decomposed(text: str) -> None:
    """Check that a text is split alike whether its accents are characters of their own."""
    assert words(unicodedata.normalize("NFD", text)) == words(text)


def test_words_are_tokens() -> None:
    """Check that names and texts have the same tokens, which are never empty and have no space."""
    chars = [*random.Random(2).sample(EVERY_CHAR, 20_000), *(" -/'eT4:.\u0301" * 2_500)]
    random.Random(3).shuffle(chars)
    text = "".join(chars)
    tokens = words(text)
    assert tokens == [token.text for token in normalized(tokenize(text))]
    assert all(token and not any(char.isspace() for char in token) for token in tokens)
