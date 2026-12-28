"""Tests for which language tags browl accepts, and whether their languages are registered (`browl.language_tags`)."""

import pytest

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
