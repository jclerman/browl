"""Tests for which language tags browl accepts, and whether their languages are registered (`browl.language_tags`)."""

import itertools
from importlib.resources import files
from string import ascii_lowercase

import pytest
from iana_bcp47._registry import get_registry

from browl.language_tags import LANGUAGE_TAG_EXAMPLES, is_language_tag, is_registered


@pytest.mark.parametrize(
    "tag",
    ["en", "gsw", "en-US", "EN-us", "es-419", "zh-Hant", "zh-Hant-TW", "zh-yue", "zh-yue-Hant-HK", "sr-Latn-419", "iw"],
)
def test_supported(tag: str) -> None:
    """Check each combination of parts, in any case."""
    assert is_language_tag(tag)
    assert is_registered(tag)


@pytest.mark.parametrize(
    "tag",
    [
        *("", "e", "en_US", "en-", "-en", "en--US", "en us", " en", "en\n", "a1", "é", "engl", "toolonglanguage"),
        *("en-U", "en-41", "en-4199", "en-US-Latn", "en-US-US", "en-Latn-Cyrl", "zh-yue-cmn", "en--ltr"),
        *("de-1996", "ca-valencia", "en-x-mine", "x-mine", "i-klingon", "en-u-co-phonebk"),  # BCP 47 allows these
        *("\u017fv", "\u212ao"),  # the long s and the Kelvin sign, which match `s` and `k` without `re.ASCII`
    ],
)
def test_unsupported(tag: str) -> None:
    """Check that malformed tags, and valid ones with parts browl doesn't support, are refused."""
    assert not is_language_tag(tag)


@pytest.mark.parametrize(
    ("tag", "registered"),
    [
        pytest.param("jp", False, id="language"),
        pytest.param("jp-JP", False, id="language with region"),
        pytest.param("en-yue", False, id="extended language of another"),
        pytest.param("zh-aaa", False, id="extended language"),
        pytest.param("ZH-Yue", True, id="case"),
        pytest.param("qab", True, id="private use"),
        pytest.param("en-YY", True, id="region not looked up"),
        pytest.param("en-Latm", True, id="script not looked up"),
    ],
)
def test_registered(tag: str, registered: bool) -> None:
    """Check which languages and extended languages count as registered."""
    assert is_language_tag(tag)
    assert is_registered(tag) is registered


def test_examples() -> None:
    """Check that the API docs' examples are tags browl accepts, as it keeps them."""
    for tag in LANGUAGE_TAG_EXAMPLES:
        assert is_language_tag(tag)
        assert is_registered(tag)
        assert tag == tag.lower()


def registry_records(kind: str) -> dict[str, list[str]]:
    """Return the prefixes of each subtag of a kind, read from the text of the registry the package holds.

    It's read apart from the package's code, to check that. A range such as `qaa..qtz` is given as all it covers.
    """
    text = files("iana_bcp47").joinpath("language-subtag-registry.txt").read_text(encoding="utf-8")
    records: dict[str, list[str]] = {}
    for record in text.split("\n%%\n")[1:]:
        fields = [line.partition(": ")[::2] for line in record.splitlines() if not line.startswith(" ")]
        if ("Type", kind) not in fields:
            continue
        [subtag] = (value for name, value in fields if name == "Subtag")
        first, _, last = subtag.partition("..")
        covered = [first]
        if last:
            assert (first[0], last[0], len(first), len(last)) == ("q", "q", 3, 3)
            letters = map("".join, itertools.product("q", ascii_lowercase, ascii_lowercase))
            covered = [code for code in letters if first <= code <= last]
        for code in covered:
            records[code] = [value for name, value in fields if name == "Prefix"]
    return records


def test_registry_languages() -> None:
    """Check every 2- and 3-letter code against the registry's text, as the module that looks them up is private."""
    registered = registry_records("language").keys()
    assert len(registered) > 8000  # so an empty or cut registry fails
    assert {"en", "zh", "gsw", "iw", "qaa", "qtz"} <= registered
    codes = {"".join(letters) for n in (2, 3) for letters in itertools.product(ascii_lowercase, repeat=n)}
    assert {code for code in codes if is_registered(code)} == {code for code in registered if len(code) <= 3}


def test_registry_extended_languages() -> None:
    """Check every extended language against the registry's text, after its own prefix and after others'."""
    extended = registry_records("extlang")
    assert len(extended) > 200
    assert extended["yue"] == ["zh"]
    prefixes = {prefix for each in extended.values() for prefix in each} | {"en"}
    for code, own in extended.items():
        assert own  # each has one, or none would be accepted
        assert {prefix for prefix in prefixes if is_registered(f"{prefix}-{code}")} == set(own)


def test_registry_entry() -> None:
    """Check the types browl relies on: a text of prefixes, not a tuple, would match parts of one."""
    registry = get_registry()
    entry = registry.lookup("extlang", "yue")
    assert entry is not None
    assert entry.prefixes == ("zh",)
    assert registry.lookup("extlang", "aaa") is None
    assert registry.lookup("language", "jp") is None


@pytest.mark.parametrize("tag", ["en_US", "", "de-1996"])
def test_registered_unsupported(tag: str) -> None:
    """Check that a tag of a form browl doesn't accept isn't looked up."""
    with pytest.raises(ValueError, match="not a language tag browl accepts"):
        is_registered(tag)
