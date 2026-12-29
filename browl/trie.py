"""A trie, to find multi-word terms in text (DESIGN.md §3, Entity mentions in prose)."""

from collections.abc import Iterator, Sequence
from enum import Enum


class _Marker(Enum):
    """Marks the end of a sequence in a `Trie`."""

    LEAF = "leaf"


class Trie(dict):
    """A trie (prefix tree) of nested dicts, keyed by the sequences' next elements, which may be any hashable objects.

    `Trie.LEAF`, with value None, marks where a sequence ends. Other keys beside it continue longer sequences.

    It's a reference implementation, for a wrapper of marisa-trie to follow. Compared with marisa-trie 1.4.2:

    - Pros: it's simple, needs no dependency, can be added to at any time, holds any hashable elements (marisa-trie:
      only strings), and is a little faster to search.
    - Cons: it takes far more memory, is slower to build when large, and each process must build its own. marisa-trie's
      is a file, which processes can share by memory-mapping it.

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
