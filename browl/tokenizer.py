"""The tokenizer of names and of the text they're looked for in (DESIGN.md §3, Entity mentions in prose).

The mentions hook's build key covers this module, as the names' tokens are stored (`browl.precache.mentions`).
"""

import re
from collections.abc import Sequence
from typing import NamedTuple

from browl.names import fold, without_accents

SPACE_LIKE = "-/"
"""The characters treated as whitespace directly between a non-space and a letter or digit; elsewhere, they're tokens.
So "T cell" and "T-cell" have the same tokens, but "CD4" and "CD4-" don't."""

_VARIANTS = str.maketrans(
    {
        **dict.fromkeys("\u2018\u2019\u02bc", "'"),  # typographic apostrophes
        **dict.fromkeys("\u2010\u2011\u2013\u2212", "-"),  # hyphens, the en dash and the minus sign
        "_": ":",  # as IDs are written with either: HP_0001250, HP:0001250
    }
)
"""Characters that are the same token as another. Each stands for one character, so replacing them moves nothing."""

_ASCII_VARIANTS = [(chr(code), char) for code, char in _VARIANTS.items() if chr(code).isascii()]

_WORD = r"[^\W_]"  # a letter or digit: `re`'s \w is `str.isalnum` and the underscore
_TOKEN = re.compile(rf"{_WORD}+|(?!(?<=\S)[{re.escape(SPACE_LIKE)}](?={_WORD}))\S")


class Token(NamedTuple):
    """A token of a text: a run of letters and digits, or one other character.

    Attributes:
        text: It, folded (`browl.names.fold`), with one kind of apostrophe and hyphen, and `:` for `_`.
        start: Where it starts in the text as given.
        end: Where it ends there, just after any combining marks that folding removed. Several tokens can come from one
            character, such as "½"; each then has the whole character's span.
    """

    text: str
    start: int
    end: int


def words(text: str) -> list[str]:
    """Return the text of each of a text's tokens (`tokenize`), such as a name's.

    Examples:
        >>> words("T-cell"), words("CD4-"), words("Crohn\u2019s disease")
        (['t', 'cell'], ['cd4', '-'], ['crohn', "'", 's', 'disease'])
        >>> words("HP_0001250") == words("HP:0001250")
        True
    """
    return _split(text.lower() if text.isascii() else "".join(_folded(text)))


def cased_words(text: str) -> list[str]:
    """Return the text of each of a text's tokens as `words` does, but with its case kept.

    Examples:
        >>> cased_words("pH"), cased_words("Li-RADS")
        (['pH'], ['Li', 'RADS'])
    """
    return _split(without_accents(text))


def tokenize(text: str) -> list[Token]:
    """Return a text's tokens, with their spans in the text as given.

    Examples:
        >>> [(token.text, token.start, token.end) for token in tokenize("Straße, x")]
        [('strasse', 0, 6), (',', 6, 7), ('x', 8, 9)]
    """
    if text.isascii():
        return [Token(match[0], *match.span()) for match in _TOKEN.finditer(_with_variants(text.lower()))]
    pieces = _folded(text)
    origins = [index for index, piece in enumerate(pieces) for _ in piece]
    return [
        Token(match[0], origins[match.start()], _end(origins, match.end(), len(text)))
        for match in _TOKEN.finditer(_with_variants("".join(pieces)))
    ]


def _split(folded: str) -> list[str]:
    return _TOKEN.findall(_with_variants(folded))


def _with_variants(folded: str) -> str:
    """Return a text with `_VARIANTS` replaced: in ASCII, one by one, which is 30 times faster than `translate`."""
    if not folded.isascii():
        return folded.translate(_VARIANTS)
    for variant, char in _ASCII_VARIANTS:
        folded = folded.replace(variant, char)
    return folded


def _folded(text: str) -> list[str]:
    """Return what each character of a text folds to: nothing, for a combining mark."""
    return [char.lower() if char.isascii() else fold(char) for char in text]


def _end(origins: Sequence[int], end: int, length: int) -> int:
    """Return where a token ends in a text as given, from where it ends in the folded one.

    Args:
        origins: The index in the text of the character each folded character came from.
        end: The index just after the token's last folded character.
        length: The text's length.
    """
    if end == len(origins):
        return length
    last, following = origins[end - 1], origins[end]
    return following if following > last else last + 1
