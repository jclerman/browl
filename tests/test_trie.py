"""Unit tests for trie.py."""

import copy
import pickle
import random
from collections.abc import Callable, Hashable, Sequence

import pytest

from browl.trie import MAX_KEY_CHARS, TokenTrie, Trie


@pytest.mark.parametrize("sequence", [("a",), ("a", "b", "c")])
def test_trie_insert_and_contains(sequence: Sequence) -> None:
    """Confirm that inserting a sequence makes it findable, and that prefixes aren't considered complete sequences."""
    trie = Trie()
    trie.insert(sequence)

    assert trie.contains(sequence)
    assert trie.contains(sequence, require_complete=False)
    assert not trie.contains(sequence[:-1])  # Check that the prefix is not considered a complete sequence
    assert trie.contains(sequence[:-1], require_complete=False)


def test_trie_empty() -> None:
    """Confirm that an empty trie contains nothing, not even the empty prefix."""
    assert not Trie().contains(())
    assert not Trie().contains((), require_complete=False)


@pytest.mark.parametrize("require_complete", [True, False])
@pytest.mark.parametrize("sequence", [("lung",), ("left", "kidney"), ("left", "lung", "upper")])
def test_trie_contains_absent(sequence: Sequence, require_complete: bool) -> None:
    """Confirm that a sequence that's neither stored nor a prefix of a stored one isn't found."""
    assert not Trie([("left", "lung")]).contains(sequence, require_complete=require_complete)


@pytest.mark.parametrize("element", [None, "leaf", "", 0, 1, True])
def test_trie_marker_is_no_element(element: Hashable) -> None:
    """Confirm that no ordinary element is taken for the end of a sequence."""
    trie = Trie([("a", element, "b")])

    assert not trie.contains(("a",))
    assert trie.contains(("a", element, "b"))
    assert list(trie.match_ends(("a", element, "b"))) == [3]


@pytest.mark.parametrize(
    "duplicate",
    [copy.copy, copy.deepcopy, lambda trie: pickle.loads(pickle.dumps(trie))],
    ids=["copy", "deepcopy", "pickle"],
)
def test_trie_duplicates(duplicate: Callable[[Trie], Trie]) -> None:
    """Confirm that a copied or pickled trie still finds its sequences."""
    trie = duplicate(Trie([("left", "lung")]))

    assert trie.contains(("left", "lung"))
    assert trie.longest_match(("left", "lung")) == 2


def test_trie_long_sequence() -> None:
    """Confirm that a sequence longer than Python's recursion limit can be stored and found."""
    sequence = ["word"] * 5000

    assert Trie([sequence]).contains(sequence)


def test_trie_from_sequences() -> None:
    """Confirm that sequences given at instantiation are all stored, and share nodes for shared prefixes."""
    # The second sequence is a prefix of the first; the third shares only its first element.
    seqs = [("red", "fish", "soup"), ("red", "fish"), ("red", "herring"), ("blue", "fish")]
    trie = Trie(seqs)

    end = {Trie.LEAF: None}
    assert trie == {
        "red": {"fish": {"soup": end, Trie.LEAF: None}, "herring": end},
        "blue": {"fish": end},
    }
    for seq in seqs:
        assert trie.contains(seq)


@pytest.mark.parametrize(
    ("text", "start", "ends"),
    [
        pytest.param("left lung upper lobe", 0, [2, 4], id="nested matches"),
        pytest.param("left lung upper part", 0, [2], id="falls back to the last complete match"),
        pytest.param("left lung upper", 0, [2], id="text ends within a longer sequence"),
        pytest.param("left kidney", 0, [], id="only a prefix"),
        pytest.param("the left lung", 0, [], id="begins later"),
        pytest.param("the left lung", 1, [3], id="from start"),
        pytest.param("left lung", 2, [], id="start at the end"),
        pytest.param("", 0, [], id="no tokens"),
    ],
)
def test_trie_matches(text: str, start: int, ends: list[int]) -> None:
    """Confirm that every complete sequence beginning at the start index is found, and which is the longest."""
    trie = Trie([("left", "lung"), ("left", "lung", "upper", "lobe")])

    assert list(trie.match_ends(text.split(), start)) == ends
    assert trie.longest_match(text.split(), start) == (ends[-1] if ends else None)


def test_trie_matches_ignore_empty_sequence() -> None:
    """Confirm that a stored empty sequence never matches, so a scan can't stall on it."""
    trie = Trie([()])

    assert trie.contains(())
    assert list(trie.match_ends(["lung"])) == []
    assert trie.longest_match(["lung"]) is None


def test_trie_matches_from_first_token() -> None:
    """Confirm that matches begin at the first token by default."""
    trie = Trie([("left", "lung")])

    assert list(trie.match_ends(["left", "lung"])) == [2]
    assert trie.longest_match(["left", "lung"]) == 2


def test_trie_negative_start() -> None:
    """Confirm that a negative start is refused, rather than wrapping round to the first token."""
    trie = Trie([("c", "a")])

    with pytest.raises(ValueError, match="start is negative"):
        list(trie.match_ends(["a", "b", "c"], start=-1))
    with pytest.raises(ValueError, match="start is negative"):
        trie.longest_match(["a", "b", "c"], start=-1)


def test_trie_lookups_add_nothing() -> None:
    """Confirm that looking for sequences that aren't stored doesn't add nodes."""
    trie = Trie([("left", "lung")])
    before = copy.deepcopy(trie)

    trie.contains(("left", "kidney"))
    trie.longest_match(["left", "kidney"])
    list(trie.match_ends(["right", "lung"]))

    assert trie == before


def token_trie(sequences: Sequence[Sequence[str]]) -> TokenTrie:
    """Return a `TokenTrie` of the sequences, stored and loaded again."""
    return TokenTrie.from_bytes(TokenTrie(map(TokenTrie.key, sequences)).to_bytes())


def test_token_trie_matches_as_trie() -> None:
    """Confirm that a `TokenTrie` finds what a `Trie` does, at every start, for the same sequences and texts.

    The tokens share prefixes, and include punctuation, non-ASCII characters and a NUL, so that a match by characters
    rather than whole tokens would show.
    """
    rng = random.Random(88)
    tokens = ["a", "ab", "abc", "b", "-", "é", "\U0001d400", "\x00", "a\x00", "cell", "cells"]
    sequences = [rng.choices(tokens, k=rng.randint(0, 6)) for _ in range(3000)]
    reference, trie = Trie(sequences), token_trie(sequences)
    found = 0
    for _ in range(300):
        text = rng.choices([*tokens, "unknown"], k=rng.randint(0, 30))
        expected = [list(reference.match_ends(text, start)) for start in range(len(text) + 1)]
        assert [list(trie.match_ends(text, start)) for start in range(len(text) + 1)] == expected
        matches = [(start, end) for start, ends in enumerate(expected) for end in ends]
        assert [(match.start, match.end) for match in trie.matches(text)] == matches
        assert all(match.id == trie.id(TokenTrie.key(text[match.start : match.end])) for match in trie.matches(text))
        found += len(matches)
    assert found > 1000


def test_token_trie_ids() -> None:
    """Confirm that terms' IDs count from 0, a repeated one's once, and an absent one has none."""
    trie = token_trie([["left", "lung"], ["left"], ["left", "lung"]])

    assert sorted(trie.id(key) for key in ("left ", "left lung ")) == [0, 1]
    assert len(trie) == 2
    with pytest.raises(KeyError):
        trie.id("lung ")


def test_token_trie_long_keys() -> None:
    """Confirm that the longest key is found, also beside tokens longer than any key, and a longer one refused."""
    longest = ["a" * (MAX_KEY_CHARS - 3), "b"]
    trie = token_trie([longest])

    assert list(trie.match_ends(["x" * 5000, *longest, "b"], start=1)) == [3]
    assert list(trie.match_ends(["a" * 5000, "b"])) == []
    with pytest.raises(ValueError, match="longer than"):
        token_trie([[*longest, ""]])


def test_token_trie_search_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Confirm that each token's search is given at most the longest key's characters, however long the text."""
    trie = token_trie([["left", "lung"]])
    searched: list[int] = []

    class Recorder:
        def iter_prefixes_with_ids(self, text: str) -> list[tuple[str, int]]:
            searched.append(len(text))
            return []

    monkeypatch.setattr(trie, "_trie", Recorder())
    text = ["a" * (3 * MAX_KEY_CHARS), *["b"] * MAX_KEY_CHARS]
    assert list(trie.matches(text)) == []
    assert (len(searched), max(searched)) == (len(text), MAX_KEY_CHARS)
    searched.clear()
    assert list(trie.match_ends(text)) == []
    assert searched == [MAX_KEY_CHARS]


def test_token_trie_refuses() -> None:
    """Confirm that a token with a space is refused, stored or looked for, and so is a negative start."""
    trie = token_trie([["left", "lung"]])

    with pytest.raises(ValueError, match="contains a space"):
        TokenTrie.key(["left lung"])
    with pytest.raises(ValueError, match="contains a space"):
        list(trie.matches(["left lung"]))
    with pytest.raises(ValueError, match="start is negative"):
        list(trie.match_ends(["left", "lung"], start=-1))
