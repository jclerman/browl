"""Tests for RFC 3987's grammar, and an IRI's parts (`browl.iris`)."""

import time

import pytest

from browl.iris import is_iri, path_and_fragment


@pytest.mark.parametrize(
    "iri",
    [
        *(
            "http://example.org/a",
            "http://example.org",
            "http://example.org/x#b",
            "http://example.org//a",
            "HTTP://E.org",
        ),
        *("urn:isbn:0451450523", "mailto:a@b.org", "tag:x,2020:y", "ht-tp+a.b:x", "a:", "file:///a/b", "a:/b", "a:?#"),
        *("http://example.org/%C3%A9?q=a/b?c#d/?", "http://example.org/a(b)'c;d=e", "http://u:p@example.org:/x"),
        *("http://example.org/é", "http://例え.jp/x", "http://example.org/😀", "http://example.org/\u00a0"),
        *("http://example.org/?\ue000", "a:\U000e1000", "a:\U000dfffd", "a:\uf900", "a:\ufdf0"),
        *("a:?\U000f0000", "a:?\U00100000"),
        *("http://example.org/%c3%a9", "http://example.org/~me", "a:?b@c", "a:#b:c@d"),
        *("http://127.0.0.1/", "http://[::1]:80/x", "http://[2001:db8::1:2.3.4.5]/", "http://[::]"),
    ],
)
def test_is_iri(iri: str) -> None:
    """Check that valid IRIs are accepted: any scheme, host or none, and non-ASCII characters."""
    assert is_iri(iri)


@pytest.mark.parametrize(
    "text",
    [
        *("", "foo", "example.org/a", ":x", "1a:b", "ht_tp:x", "é:x"),
        *(
            f"http://example.org/a{char}b"
            for char in ' <>"{}|^`\\[]\n\x00\x1f\x7f\x85\ue000\ufffe\ufdd0\ud800\U0001ffff'
        ),
        *("http://example.org/a\n", "a:\U000e0fff", "a:\ufffd", "a:#\ue000", "http://\ue000/"),
        *(
            "http://example.org/x#b#c",
            "http://example.org/#a[1]",
            "http://example.org/%zz",
            "http://example.org/%4",
            "a:%",
        ),
        *("http://[bad/x", "http://[bad]/", "http://[::1::2]/", "http://[1:2]/", "http://[::1%25en0]/", "http://[]/"),
        *(
            "http://[::1]x/",
            "http://[::256.1.1.1]/",
            "http://a]/",
            "http://a:9x/y",
            "http://a:1:2/",
            "http://a@b@c/",
        ),
        "http://[v1.a]/",  # RFC 3987's form for IP versions yet to come, which none uses
    ],
)
def test_is_iri_rejects(text: str) -> None:
    """Check that what isn't an absolute IRI is refused, by its characters, escapes, host, port or fragment."""
    assert not is_iri(text)


@pytest.mark.parametrize("text", [f"http://{part * 25_000}|" for part in ("a", "a:", "a@", "a/")])
def test_is_iri_long(text: str) -> None:
    """Check that a long invalid IRI is refused quickly, without the matching's time growing as its length's square."""
    start = time.process_time()
    assert not is_iri(text)
    assert time.process_time() - start < 1


@pytest.mark.parametrize(
    ("iri", "parts"),
    [
        ("http://example.org/a/b?q#c", ("/a/b", "c")),
        ("http://example.org", ("", "")),
        ("urn:x:y", ("x:y", "")),
        ("http://[bad/x", ("/x", "")),  # `urlsplit` raises `ValueError` for this and the next, a valid IRI
        ("http://example.org\u2100/x", ("/x", "")),
        ("", ("", "")),
    ],
)
def test_path_and_fragment(iri: str, parts: tuple[str, str]) -> None:
    """Check an IRI's path and fragment, whatever its host."""
    assert path_and_fragment(iri) == parts
