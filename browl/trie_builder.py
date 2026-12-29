"""Build a `TokenTrie` in a process of its own, from a file of its keys (`python -m browl.trie_builder KEYS TRIE`).

marisa-trie holds the GIL for as long as it builds, seconds on NCBITaxon, which would stall every page served meanwhile
(DESIGN.md §2.5, Entity mentions). It also takes several times the keys' size in memory, which goes with the process.

The module imports little, so that the process starts quickly.
"""

import sys
from collections.abc import Iterable, Iterator
from pathlib import Path

from browl.trie import TokenTrie


def write_keys(keys: Iterable[str], path: Path) -> None:
    r"""Write a trie's keys to a file, one to a line, in UTF-8.

    Raises:
        ValueError: A key contains a newline, `"\n"`, or can't be encoded, as with a lone surrogate.
    """
    with path.open("wb") as file:
        for key in keys:
            if "\n" in key:
                raise ValueError("a key contains a newline")
            file.write(f"{key}\n".encode())


def read_keys(path: Path) -> Iterator[str]:
    r"""Yield the keys that `write_keys` wrote. Only `"\n"` ends a line in a binary file, not e.g. `"\r"` or U+2028."""
    with path.open("rb") as file:
        for line in file:
            yield line[:-1].decode()


def _main(keys: str, trie: str) -> None:
    Path(trie).write_bytes(TokenTrie(read_keys(Path(keys))).to_bytes())


if __name__ == "__main__":
    _main(*sys.argv[1:])
