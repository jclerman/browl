"""A trie, to find multi-word terms in text (DESIGN.md §3, Entity mentions in prose)."""

from collections.abc import Iterable, Iterator, Sequence
from enum import Enum
from itertools import accumulate
from typing import NamedTuple, Self

import marisa_trie

MAX_KEY_CHARS = 1000
"""The longest key of a `TokenTrie`: its tokens' characters, and one more for each. It bounds the work a token of a text
takes, however long the text or its tokens are."""


class _Marker(Enum):
    """Marks the end of a sequence in a `Trie`."""

    LEAF = "leaf"


class Trie(dict):
    """A trie (prefix tree) of nested dicts, keyed by the sequences' next elements, which may be any hashable objects.

    `Trie.LEAF`, with value None, marks where a sequence ends. Other keys beside it continue longer sequences.

    It's a reference implementation, which `TokenTrie`, a wrapper of marisa-trie, follows. Compared with marisa-trie
    1.4.2:

    - Pros: it's simple, needs no dependency, can be added to at any time, holds any hashable elements (marisa-trie:
      only strings), and is a little faster to search.
    - Cons: it takes far more memory, is slower to build when large, and each process must build its own. marisa-trie's
      can be stored as bytes, and loaded in milliseconds.

    Measured on an Apple M3 Pro (memory; time to build; time to search, per word of text):

    | Names | `Trie` | marisa-trie |
    | --- | --- | --- |
    | RadLex, 91 K | 58 MB; 0.17 s; 0.31 µs | 0.6 MB; 0.19 s; 0.44 µs |
    | NCBITaxon, 3.6 M | 1,331 MB; 5.6 s; 0.42 µs | 18 MB; 1.8 s; 0.50 µs |
    """

    # An enum member can't equal any ordinary element of a sequence, and stays the same object when a trie is copied or
    # pickled.
    LEAF = _Marker.LEAF

    def __init__(self, sequences: Sequence[Sequence] = ()):
        """Build a trie of the sequences, e.g. multi-word terms split into words."""
        super().__init__()
        for sequence in sequences:
            self.insert(sequence)

    def insert(self, sequence: Sequence) -> None:
        """Insert a sequence.

        Examples:
            >>> trie = Trie([["red", "fish"], ["blue", "fish"], ["red", "herring"]])
            >>> end = {Trie.LEAF: None}
            >>> trie == {"red": {"fish": end, "herring": end}, "blue": {"fish": end}}
            True
        """
        node = self
        for element in sequence:
            node = node.setdefault(element, Trie())
        node[Trie.LEAF] = None

    def contains(self, sequence: Sequence, require_complete: bool = True) -> bool:
        """Test whether a sequence is stored, or if not `require_complete`, is the start of a stored one."""
        node = self
        for element in sequence:
            if element not in node:
                return False
            node = node[element]
        return Trie.LEAF in node or (not require_complete and bool(node))  # only an empty trie's root is empty

    def match_ends(self, tokens: Sequence, start: int = 0) -> Iterator[int]:
        """Yield where each stored sequence that begins at `tokens[start]` ends, shortest first.

        Only complete sequences match, never just a prefix of one. An empty sequence never matches, even if stored.

        Args:
            tokens: Sequence (e.g., the words of a text) to look in.
            start: Index in `tokens` where the matches must begin.

        Yields:
            The index just after each match, so that `tokens[start:end]` is the match.

        Raises:
            ValueError: `start` is negative.

        Examples:
            >>> trie = Trie([["left", "lung"], ["left", "lung", "upper", "lobe"]])
            >>> list(trie.match_ends(["the", "left", "lung", "upper", "lobe"], start=1))
            [3, 5]
        """
        if start < 0:
            raise ValueError("start is negative")
        node = self
        for index in range(start, len(tokens)):
            if tokens[index] not in node:
                return
            node = node[tokens[index]]
            if Trie.LEAF in node:
                yield index + 1

    def longest_match(self, tokens: Sequence, start: int = 0) -> int | None:
        """Return where the longest stored sequence that begins at `tokens[start]` ends.

        To choose among overlapping matches, use `match_ends`: a shorter match may fit beside a longer one that begins
        later. As there, only complete sequences match, and never an empty one.

        Args:
            tokens: Sequence (e.g., the words of a text) to look in.
            start: Index in `tokens` where the match must begin.

        Returns:
            The index just after the match, so that `tokens[start:end]` is the match; None if there is none.

        Raises:
            ValueError: `start` is negative.

        Examples:
            >>> trie = Trie([["left", "lung"], ["left", "lung", "upper", "lobe"]])
            >>> trie.longest_match(["the", "left", "lung", "upper", "part"], start=1)
            3
        """
        return max(self.match_ends(tokens, start), default=None)


class Match(NamedTuple):
    """A stored term found in a text's tokens.

    Attributes:
        start: The index of its first token.
        end: The index just after its last.
        id: The term's ID (`TokenTrie.id`).
    """

    start: int
    end: int
    id: int


class TokenTrie:
    """Finds which of many stored terms, each a sequence of tokens, occur in a text. Can't be changed once built.

    It wraps marisa-trie, which is compact but stores only strings, called keys. A term's key is its tokens joined into
    a string, with a space after each (`key`): that of ["left", "lung"] is "left lung ". The trailing space is an
    artifact of that, not part of the term: it only marks where the last token ends, so that "left lung" isn't found in
    "left lungs".

    A text's tokens are joined the same way, so what follows a term in the text doesn't matter. "Left lung. The right
    lung" becomes "left lung . the right lung ", in which "left lung " is found.

    Each term has a unique integer ID (`id`), which the derived database's tables use to lead from it to its entities.
    """

    def __init__(self, keys: Iterable[str] = ()) -> None:
        """Build a trie of the terms with these keys (`key`), which are read once; repeats count once.

        Raises:
            ValueError: A key is longer than `MAX_KEY_CHARS`.
        """
        self._trie = marisa_trie.Trie(_key_check(keys))

    @staticmethod
    def key(tokens: Sequence[str]) -> str:
        """Return the key of a term, or the same form of a text: its tokens, with a space after each.

        It's public because callers pass terms as keys, both to build a trie and to get their IDs (`id`), and can store
        the keys in between.

        Raises:
            ValueError: A token contains a space.

        Examples:
            >>> TokenTrie.key(["left", "lung"])
            'left lung '
        """
        key = "".join([f"{token} " for token in tokens])
        if key.count(" ") != len(tokens):
            raise ValueError("a token contains a space")
        return key

    @classmethod
    def from_bytes(cls, data: bytes) -> Self:
        """Return the trie that `to_bytes` gave."""
        trie = cls()
        trie._trie.frombytes(data)
        return trie

    def to_bytes(self) -> bytes:
        """Return the trie as bytes, to store."""
        return self._trie.tobytes()

    def __len__(self) -> int:
        """Return how many terms it holds."""
        return len(self._trie)

    def id(self, key: str) -> int:
        """Return the ID of the term with this key: IDs count from 0, in no particular order.

        Raises:
            KeyError: It isn't stored.
        """
        return self._trie.key_id(key)

    def match_ends(self, tokens: Sequence[str], start: int = 0) -> Iterator[int]:
        """Yield where each stored term that begins at `tokens[start]` ends, shortest first, as `Trie.match_ends` does.

        To search a whole text, use `matches`, which joins its tokens once rather than from each start.

        Raises:
            ValueError: `start` is negative, or a token contains a space.

        Examples:
            >>> trie = TokenTrie(map(TokenTrie.key, [["left", "lung"], ["left", "lung", "upper", "lobe"]]))
            >>> list(trie.match_ends(["the", "left", "lung", "upper", "lobe"], start=1))
            [3, 5]
        """
        if start < 0:
            raise ValueError("start is negative")
        within = tokens[
            start : start + MAX_KEY_CHARS
        ]  # enough, because each token takes at least a character of the key
        for match in self._at(self.key(within), 0, start):
            yield match.end

    def matches(self, tokens: Sequence[str]) -> Iterator[Match]:
        """Yield every stored term in a text's tokens, overlapping ones included, by start, then shortest first.

        It finds what `match_ends` does from each token, and the terms' IDs. The time it takes grows with the text, not
        its square: each token's matches take at most `MAX_KEY_CHARS` characters to find.

        Raises:
            ValueError: A token contains a space.

        Examples:
            >>> trie = TokenTrie(map(TokenTrie.key, [["left", "lung"], ["lung"]]))
            >>> [(match.start, match.end) for match in trie.matches(["the", "left", "lung", "."])]
            [(1, 3), (2, 3)]
        """
        text = self.key(tokens)
        offsets = accumulate((len(token) + 1 for token in tokens), initial=0)
        for start, offset in zip(range(len(tokens)), offsets, strict=False):
            yield from self._at(text, offset, start)

    def _at(self, text: str, offset: int, start: int) -> Iterator[Match]:
        """Yield the stored terms whose keys a joined text has at an offset, where its token `start` begins."""
        for key, id_ in self._trie.iter_prefixes_with_ids(text[offset : offset + MAX_KEY_CHARS]):
            if key:  # an empty term never matches
                yield Match(start, start + key.count(" "), id_)


def _key_check(keys: Iterable[str]) -> Iterator[str]:
    """Yield the keys, checking each one's length."""
    for key in keys:
        if len(key) > MAX_KEY_CHARS:
            raise ValueError(f"a key is longer than {MAX_KEY_CHARS} characters")
        yield key
