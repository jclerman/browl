"""The tokenizer of names and of the text they're looked for in (DESIGN.md §3, Entity mentions in prose).

It has two steps: `tokenize` splits a text as written, by rules that are all in this module's patterns, and
`normalized` makes the tokens comparable, without changing where they start or end. `words` does both. The mentions
hook's build key covers this module, as the names' tokens are stored (`browl.precache.mentions`).
"""

import re
from collections.abc import Callable, Iterable, Iterator
from typing import NamedTuple

import regex

from browl.names import fold, without_accents

SPACE_LIKE = "-/"
"""The characters treated as whitespace directly between a non-space and a letter or digit; elsewhere, they're tokens.
So "T cell" and "T-cell" have the same tokens, but "CD4" and "CD4-" don't."""

_SAME_AS = {
    "'": "\u2018\u2019\u02bc\uff07",  # typographic apostrophes
    "-": "\u2010\u2011\u2013\u2212\u207b\u208b\ufe32\ufe63\uff0d",  # hyphens, the en dash and the minus sign
    "/": "\uff0f",
    ".": "\u2024\ufe52\uff0e",
    # The underscore too, as IDs are written with either: HP_0001250, HP:0001250.
    ":": "_\ufe13\ufe55\uff1a\ufe33\ufe34\ufe4d\ufe4e\ufe4f\uff3f",
}
"""The characters that the rules name, each with every other one that's normalized to it. Unicode has no property for
these; folding alone would give most of them."""

_RULES = r"""
    {word} (?:
        (?:
            {joiner}++                                                      # HP:0001250, part_of
            | (?<= {digit} {marks} ) {period} (?= {digit} )                 # EC:1.1.1.2
            | (?<= {letter} {marks} ) {period} (?= {letter} )               # google.com, E.coli,
                (?! {upper} {marks} {lower} )                               # but not "cervicitis.Then"
        )
        {word}
    )*+
    | (?! (?<= [^{space}] ) {space_like} (?= {start} ) ) [^{space}]         # any other character but a space
"""
"""The rules that split a text, as a verbose pattern of a token, with names for its character classes.

A match can't start or end within a token, so what the first part joins is found only whole. Quantifiers are possessive,
so that the time stays linear."""


def _any_of(chars: str) -> str:
    """Return a regex character class of these characters and those that are the same (`_SAME_AS`)."""
    return f"[{re.escape(''.join(char + _SAME_AS[char] for char in chars))}]"


_CLASSES = {
    "start": rf"[[\p{{L}}\p{{N}}]--{_any_of("'")}]",  # of a word; U+02BC is a letter in Unicode, but an apostrophe here
    "letter": r"\p{L}",
    "digit": r"\p{Nd}",
    "upper": r"\p{Lu}",
    "lower": r"\p{Ll}",
    "joiner": _any_of(":"),
    "period": _any_of("."),
    "space_like": _any_of(SPACE_LIKE),
}
_SPACE = r"\s\x1c-\x1f"  # `str.isspace`

_TOKEN = regex.compile(
    _RULES.format(**_CLASSES, space=_SPACE, marks=r"\p{M}*+", word=rf"(?:{_CLASSES['start']}\p{{M}}*+)++"),
    regex.VERBOSE | regex.VERSION1,
)


def _in_ascii(char_class: str) -> str:
    r"""Return a regex character class of the ASCII characters that another one matches.

    It's needed because ASCII text is split with `re`, which is several times as fast as `regex` at these rules, but
    doesn't understand all of `regex`'s classes, such as `\p{L}`. Deriving `re`'s classes from those, not writing them
    out by hand, keeps the two patterns' rules the same.

    Args:
        char_class: The character class, as a pattern for `regex`, e.g. `[abc]` or `\p{L}`.

    Returns:
        A character class that lists those characters, escaped, once each.

    Examples:
        >>> _in_ascii("[abcABC]")
        '[ABCabc]'
        >>> _in_ascii("[aA\u00e9]")
        '[Aa]'
        >>> _in_ascii(r"\p{Nd}")
        '[0123456789]'
    """
    pattern = regex.compile(char_class, regex.VERSION1)
    matched = "".join(char for char in map(chr, range(128)) if pattern.fullmatch(char))
    return f"[{re.escape(matched)}]"


_ASCII_CLASSES = {name: _in_ascii(char_class) for name, char_class in _CLASSES.items()}
# The same rules for ASCII text, which has no marks. `re` is several times as fast at them, which nearly halves the
# hook's time on NCBITaxon (research/P-88).
_ASCII_TOKEN = re.compile(
    _RULES.format(**_ASCII_CLASSES, space=_SPACE, marks="", word=f"{_ASCII_CLASSES['start']}++"), re.VERBOSE | re.ASCII
)

_VARIANTS = str.maketrans({variant: char for char, variants in _SAME_AS.items() for variant in variants})


class Token(NamedTuple):
    """A token of a text: words linked by joiners, such as `HP:0001250`, a word alone, or one other character.

    Attributes:
        text: It, as written (`tokenize`) or normalized (`normalized`).
        start: Where it starts in the text as given.
        end: Where it ends there.
    """

    text: str
    start: int
    end: int


def tokenize(text: str) -> Iterator[Token]:
    """Yield a text's tokens, as written.

    Examples:
        >>> [token.text for token in tokenize("T-cell, CD4- or HP:0001250.")]
        ['T', 'cell', ',', 'CD4', '-', 'or', 'HP:0001250', '.']
        >>> [token.text for token in tokenize("See google.com.Then EC:1.1.1.2")]
        ['See', 'google.com', '.', 'Then', 'EC:1.1.1.2']
    """
    for match in _pattern(text).finditer(text):
        yield Token(match[0], *match.span())


def normalize(token: str) -> str:
    """Return a token's text as it's compared: folded (`browl.names.fold`), with one character for all of `_SAME_AS`.

    Whitespace that folding makes of a character is left out, so the result can be empty.

    Examples:
        >>> normalize("HP_0001250"), normalize("Café"), normalize("\u00a8")
        ('hp:0001250', 'cafe', '')
    """
    return _one_of_each(token, fold(token))


def normalize_cased(token: str) -> str:
    """Return a token's text as `normalize` does, but with its case kept."""
    return _one_of_each(token, without_accents(token))


def normalized(tokens: Iterable[Token]) -> list[Token]:
    """Return tokens with their texts normalized, without those that leaves empty.

    Examples:
        >>> normalized(tokenize("Straße, x"))[0]
        Token(text='strasse', start=0, end=6)
    """
    return [Token(text, start, end) for written, start, end in tokens if (text := normalize(written))]


def words(text: str) -> list[str]:
    """Return the normalized text of each of a text's tokens, such as a name's.

    Examples:
        >>> words("T-cell"), words("CD4-"), words("Crohn\u2019s disease")
        (['t', 'cell'], ['cd4', '-'], ['crohn', "'", 's', 'disease'])
        >>> words("HP_0001250") == words("HP:0001250")
        True
    """
    return _words(text, normalize)


def cased_words(text: str) -> list[str]:
    """Return the text of each of a text's tokens as `words` does, but with its case kept.

    Examples:
        >>> cased_words("pH"), cased_words("Li-RADS")
        (['pH'], ['Li', 'RADS'])
    """
    return _words(text, normalize_cased)


def _pattern(text: str) -> re.Pattern[str] | regex.Pattern[str]:
    return _ASCII_TOKEN if text.isascii() else _TOKEN


def _words(text: str, normalize: Callable[[str], str]) -> list[str]:
    """Return what `tokenize` and `normalized` give, but for the spans, which take most of their time."""
    return [word for written in _pattern(text).findall(text) if (word := normalize(written))]


def _one_of_each(token: str, folded: str) -> str:
    """Return a folded token with `_VARIANTS` replaced, and without whitespace."""
    if token.isascii():
        return folded.replace("_", ":")  # its only variant; and a token has no whitespace unless folding makes some
    return "".join(folded.translate(_VARIANTS).split())
