"""Text utilities."""

from collections.abc import Iterator, Sequence
from enum import Enum


class _Marker(Enum):
    """Marks the end of a sequence in a ``Trie``."""

    LEAF = "leaf"


class Trie(dict):
    """A trie (prefix tree) implementation: Each node is a dict, and the keys are the next elements of the sequences.

    The end of each sequence is marked by the special key ``Trie.LEAF``, with value None.

    Designed for sequences of strings, but works for any hashable elements.
    """

    # An enum member can't equal any ordinary element of a sequence, and stays the same object when a trie is copied or
    # pickled.
    LEAF = _Marker.LEAF

    def __init__(self, sequences: Sequence[Sequence] = ()):
        """Build a Trie object, which is built around a ``dict``.

        If ``sequences``, a sequence of sequences, is provided, adds each sequence to the trie.

        Args:
            sequences: Sequences of sequences (e.g., list of multi-word terms) to insert into the trie.
        """
        super().__init__()
        if sequences:
            for sequence in sequences:
                self.insert(sequence)

    def insert(self, sequence: Sequence) -> None:
        """Insert ``sequence`` into the Trie.

        Args:
            sequence: Sequence (e.g., a multi-word term) to insert into the trie.

        Example:
        >>> from browl.utils import Trie
        >>> leaf = Trie.LEAF
        >>> trie = Trie(["my", "char", "trie"])
        >>> expected = {'m': {'y': {leaf: None}}, \
                        'c': {'h': {'a': {'r': {leaf: None}}}}, \
                        't': {'r': {'i': {'e': {leaf: None}}}}}
        >>> trie == expected
        True
        >>> trie2 = Trie((["red", "fish"], ["blue", "fish"], ["red", "herring"]))
        >>> expected = {'red': {'fish': {leaf: None}, 'herring': {leaf: None}}, \
                        'blue': {'fish': {leaf: None}}}
        >>> trie2 == expected
        True
        """
        if sequence:
            self.setdefault(sequence[0], Trie()).insert(sequence[1:])
        else:
            # Mark the ending of the sequence by placing a special key:value in the dict.
            # Other sequences may still use this sequence as a prefix: They'd just add more keys to the dict,
            # but this key:value pair will remain.
            self[Trie.LEAF] = None

    def contains(self, s: Sequence, require_complete: bool = True) -> bool:
        """Test whether a sequence is stored in the Trie.

        Args:
            s: Sequence (e.g., a multi-word term) to test for presence in the trie.
            require_complete: If True, require that the exact sequence is in the trie, not just as a prefix.
                If False, return True even if the sequence is a prefix of any sequence in the trie.
        """
        t = self
        seq = s
        while len(seq):
            e = seq[0]
            if e in t:
                t = t[e]
                seq = seq[1:]
            else:
                return False
        return Trie.LEAF in t or not require_complete

    def match_ends(self, tokens: Sequence, start: int = 0) -> Iterator[int]:
        """Yield where each stored sequence that begins at ``tokens[start]`` ends, shortest first.

        Only complete sequences match, never just a prefix of one. An empty sequence never matches, even if stored.

        Args:
            tokens: Sequence (e.g., the words of a text) to look in.
            start: Index in ``tokens`` where the matches must begin.

        Yields:
            The index just after each match, so that ``tokens[start:end]`` is the match.

        Example:
        >>> from browl.utils import Trie
        >>> trie = Trie([["left", "lung"], ["left", "lung", "upper", "lobe"]])
        >>> list(trie.match_ends(["the", "left", "lung", "upper", "lobe"], start=1))
        [3, 5]
        """
        node = self
        for index in range(start, len(tokens)):
            if tokens[index] not in node:
                return
            node = node[tokens[index]]
            if Trie.LEAF in node:
                yield index + 1

    def longest_match(self, tokens: Sequence, start: int = 0) -> int | None:
        """Return where the longest stored sequence that begins at ``tokens[start]`` ends.

        Only complete sequences match, never just a prefix of one. An empty sequence never matches, even if stored, so
        a scan that resumes at the returned index always advances.

        Args:
            tokens: Sequence (e.g., the words of a text) to look in.
            start: Index in ``tokens`` where the match must begin.

        Returns:
            The index just after the match, so that ``tokens[start:end]`` is the match; None if there is none.

        Example:
        >>> from browl.utils import Trie
        >>> trie = Trie([["left", "lung"], ["left", "lung", "upper", "lobe"]])
        >>> trie.longest_match(["the", "left", "lung", "upper", "part"], start=1)
        3
        """
        return max(self.match_ends(tokens, start), default=None)
