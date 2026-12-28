"""Which language tags browl accepts: the commonly used part of BCP 47 (RFC 5646), and IANA's registry of languages.

`is_language_tag` is the one rule for the tags browl accepts, in a loaded document and in `LANGUAGE_RANKING`. Whether
the language is registered is a rule of its own, `is_registered`, as the registry grows and browl's copy may be out of
date (DESIGN.md §2.4, "Language tags").
"""

import re

# Private, but the package's public names give neither the languages an extended language may follow, nor a lookup that
# covers private-use ranges. So its version is pinned exactly, and `tests/test_language_tags.py` checks what's used here
# against the registry's text: `lookup`, and an entry's `prefixes`.
from iana_bcp47._registry import get_registry

LANGUAGE_TAG_EXAMPLES = ("en", "en-us", "zh-hant-tw", "es-419")
"""The examples the API's docs give of a language tag, lowercased, as browl keeps them."""

# RFC 5646's `langtag`, without the parts it allows any number of (variants, extensions, private use), nor the languages
# of 4 to 8 letters, of which none is registered. So a tag has 16 characters at most.
LANGUAGE_TAG = (
    "(?P<language>[a-z]{2,3})"  # language: `en`
    "(?:-(?P<extended>[a-z]{3}))?"  # extended language: `yue` in `zh-yue`
    "(?:-[a-z]{4})?"  # script: `Hant` in `zh-Hant`
    "(?:-(?:[a-z]{2}|[0-9]{3}))?"  # region: `US` in `en-US`, `419` in `es-419`
)
"""The pattern of a language tag browl accepts, for use with `re.IGNORECASE` and, on a `str`, `re.ASCII`."""

_TAG = re.compile(LANGUAGE_TAG, re.IGNORECASE | re.ASCII)


def is_language_tag(tag: str) -> bool:
    """Return whether a string has the form of a language tag browl accepts, in any case; it may not be registered.

    Examples:
        >>> [is_language_tag(tag) for tag in ("en", "zh-Hant-TW", "jp")]
        [True, True, True]
        >>> [is_language_tag(tag) for tag in ("en_US", "de-1996", "en-x-mine")]
        [False, False, False]
    """
    return _TAG.fullmatch(tag) is not None


def is_registered(tag: str) -> bool:
    """Return whether the language of a tag that `is_language_tag` accepts is in IANA's registry.

    An extended language must be registered for use after the tag's language. The script and region aren't checked. The
    first call reads the registry, which takes about 20 ms.

    Examples:
        >>> [is_registered(tag) for tag in ("ja", "jp", "zh-yue", "en-yue")]
        [True, False, True, False]

    Raises:
        ValueError: `is_language_tag` doesn't accept the tag.
    """
    match = _TAG.fullmatch(tag.lower())
    if match is None:
        raise ValueError(f"not a language tag browl accepts: {tag[:100]!r}")
    language, extended = match["language"], match["extended"]
    registry = get_registry()
    if registry.lookup("language", language) is None:
        return False
    if extended is None:
        return True
    entry = registry.lookup("extlang", extended)
    return entry is not None and language in entry.prefixes
