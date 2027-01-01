"""Tests for the IRI → URL mapping (DESIGN.md §2.3)."""

import urllib.parse

import pytest
from pydantic import HttpUrl

from browl.urls import EntityURL, URLMapper, uri_fragment, uri_path

BASE = HttpUrl("http://example.com/")
PREFIX = "_browl"


def url(iri: str, base: str | HttpUrl = BASE, prefix: str = PREFIX) -> EntityURL:
    """Return an IRI's URL on a site at `base`."""
    return URLMapper(HttpUrl(base) if isinstance(base, str) else base, prefix)(iri)


def fallback(iri: str, prefix: str = PREFIX, reserved: bool = False) -> EntityURL:
    """Return the fallback URL of an IRI."""
    return EntityURL(f"/{prefix}/iri?iri={urllib.parse.quote(iri, safe='')}", None, reserved)


@pytest.mark.parametrize(
    ("iri", "expected"),
    [
        ("http://example.com/onto/Foo", ("/onto/Foo", None)),
        ("http://example.com/", ("/", None)),
        ("http://example.com", ("/", None)),  # an empty path is `/`
        ("http://example.com/onto#Foo", ("/onto", "Foo")),
        ("http://example.com/#Foo", ("/", "Foo")),
        ("http://EXAMPLE.com/onto/Foo", ("/onto/Foo", None)),  # the host is compared case-insensitively
        ("HTTP://example.com/onto/Foo", ("/onto/Foo", None)),  # and the scheme
        ("http://example.com:80/onto/Foo", ("/onto/Foo", None)),  # the default port
        ("http://example.com:/onto/Foo", ("/onto/Foo", None)),  # an empty port
        ("https://example.com:443/onto/Foo", ("/onto/Foo", None)),
        ("http://example.com/onto/a%2Fb", ("/onto/a%2Fb", None)),  # percent-escapes are kept
        ("http://example.com/a%2fb#c%7cd", ("/a%2Fb", "c%7Cd")),  # with their hex digits uppercased
        ("http://example.com/Rés#Ünï", ("/R%C3%A9s", "%C3%9Cn%C3%AF")),  # non-ASCII path and fragment, in URI form
        ("http://example.com/a b{c}", ("/a%20b%7Bc%7D", None)),  # ASCII a browser escapes in a path is escaped
        ("http://example.com/a|b^c", ("/a%7Cb%5Ec", None)),  # and what only some browsers escape (#229)
        ("http://example.com/a#b c", ("/a", "b%20c")),
        ("http://example.com/a#b\\c^d{e|f}", ("/a", "b%5Cc%5Ed%7Be%7Cf%7D")),  # in a fragment too
        ("http://example.com/a\nb#c\nd", ("/a%0Ab", "c%0Ad")),  # a newline, in the path and the fragment
        ("http://example.com/a#b#c", ("/a", "b#c")),  # a `#` in the fragment, which a browser leaves as it is
        ("http://example.com/_browlish", ("/_browlish", None)),  # not the reserved segment
        ("http://example.com/x/.well-known/y", ("/x/.well-known/y", None)),
        ("http://example.com/x/_browl", ("/x/_browl", None)),
    ],
)
def test_native(iri: str, expected: tuple[str, str | None]) -> None:
    """An IRI under `BASE_URL` gets its own path, and keeps its fragment."""
    assert url(iri) == EntityURL(*expected)


def test_native_http_and_https() -> None:
    """The `http` and `https` forms of a native IRI share a URL (U-15), whichever scheme `BASE_URL` has."""
    for base in ["http://example.com/", "https://example.com/"]:
        assert url("http://example.com/x#y", base) == url("https://example.com/x#y", base)
        assert url("https://example.com/x", base) == EntityURL("/x", None)


@pytest.mark.parametrize(
    ("base", "iri", "path"),
    [
        ("http://example.com/browl/", "http://example.com/browl/onto/Foo", "/onto/Foo"),
        ("http://example.com/browl/", "http://example.com/browl/", "/"),
        ("http://example.com/browl/", "http://example.com/browl", "/"),
        ("http://example.com/browl", "http://example.com/browl/x", "/x"),
        ("http://localhost:8000/", "http://localhost:8000/x", "/x"),
        ("http://localhost:8000/", "https://localhost:8000/x", "/x"),
        ("http://[::1]:8000/", "http://[::1]:8000/x", "/x"),  # an IP literal host, natively
        ("http://bücher.example/", "http://BÜCHER.example/x", "/x"),  # a non-ASCII host, any case
        ("http://xn--bcher-kva.example/", "http://bücher.example/x", "/x"),
        ("http://example.com/Rés/", "http://example.com/Rés/x", "/x"),  # a non-ASCII path, percent-encoded alike
        ("http://example.com/R%C3%A9s/", "http://example.com/Rés/x", "/x"),
        ("http://example.com/R%C3%A9s/", "http://example.com/R%c3%a9s/x", "/x"),  # escapes' hex in either case
    ],
)
def test_native_base(base: str, iri: str, path: str) -> None:
    """IRIs are compared with `BASE_URL` in URI form, its path left off theirs."""
    assert url(iri, base) == EntityURL(path, None)


@pytest.mark.parametrize(
    ("base", "iri"),
    [
        ("http://example.com/browl/", "http://example.com/browlish/x"),  # not under the path
        ("http://example.com/browl/", "http://example.com/BROWL/x"),  # the path is compared exactly
        ("http://example.com/Rés/", "http://example.com/r%C3%A9s/x"),
        ("http://localhost:8000/", "http://localhost/x"),  # another port
        ("http://example.com/", "http://www.example.com/x"),  # another host
        ("http://example.com/", "http://example.com.org/x"),
    ],
)
def test_not_native(base: str, iri: str) -> None:
    """An IRI not under `BASE_URL` isn't native: here, it's proxied."""
    assert url(iri, base).path.startswith(f"/{urllib.parse.urlsplit(iri).hostname}/")


@pytest.mark.parametrize(
    ("iri", "expected"),
    [
        ("http://example.org/ONTO/x", ("/example.org/ONTO/x", None)),
        ("https://example.org/ONTO/x", ("/example.org/ONTO/x", None)),  # the scheme is dropped
        ("http://example.org/onto#Foo", ("/example.org/onto", "Foo")),
        ("http://example.org", ("/example.org/", None)),
        ("http://Example.ORG/x", ("/example.org/x", None)),  # the host is normalized as BASE_URL's is
        ("http://bücher.example/Rés#é", ("/xn--bcher-kva.example/R%C3%A9s", "%C3%A9")),  # in punycode
        ("http://example.org:80/x", ("/example.org/x", None)),  # the default port is no port
        ("https://example.org:443/x", ("/example.org/x", None)),
        ("http://127.0.0.1/x", ("/127.0.0.1/x", None)),
    ],
)
def test_proxied(iri: str, expected: tuple[str, str | None]) -> None:
    """Any other plain `http` or `https` IRI gets `/{host}{path}`, and keeps its fragment."""
    assert url(iri) == EntityURL(*expected)


@pytest.mark.parametrize(
    "iris",
    [
        ("http://example.com/example.org/x", "http://example.org/x"),  # native and proxied
        ("http://example.org/x", "http://EXAMPLE.org/x", "https://Example.Org/x"),  # host case, and scheme
        ("http://example.com/onto#a", "http://EXAMPLE.com/onto#a", "https://example.com:443/onto#a"),
        ("http://example.org", "http://example.org/", "http://example.org:80/"),  # empty path, default port
    ],
    ids=["native and proxied", "host case", "native host case", "empty path and port"],
)
def test_shared_urls(iris: tuple[str, ...]) -> None:
    """Different IRIs can share a URL, for a disambiguation page to tell apart (DESIGN.md §2.3, Lookup)."""
    assert len({url(iri) for iri in iris}) == 1


@pytest.mark.parametrize(
    "iri",
    [
        "urn:uuid:6e8bc430-9c3a-11d9-9669-0800200c9a66",
        "urn:isbn:0451450523#x",
        "tag:example.org,2026:onto#Foo",
        "mailto:someone@example.org",
        "ftp://example.org/x",
        "file:///etc/passwd",
        "http:x",  # no authority
        "http:///x",  # an empty host
        "http://example.org:8080/x",  # a port
        "http://example.com:8080/x",  # BASE_URL's host, another port
        "https://example.org:80/x",  # another scheme's default port
        "http://example.org:x/x",  # not a port
        "http://example.org:8080",
        "http://example.org/x?",  # an empty query string
        "http://example.org/x?a=1",  # a query string
        "http://example.org/x?a=1#y",
        "http://example.com/x?a=1",  # natively too
        "http://user@example.org/x",  # user info
        "http://user:pw@example.com/x",
        "http://example.org/x#",  # an empty fragment
        "http://example.com/x#",
        "http://[::1]/x",  # an IP literal, not natively
        "http://[::1/x",
        "http://[::1]x/x",
        "http://exa mple.org/x",  # not a host
        "http://example.org/a/../b",  # a dot segment, which a browser would resolve
        "http://example.org/a/./b",
        "http://example.org/a/%2E%2e/b",
        "http://example.com/..",
        "http://./x",  # a dot-segment host, which becomes the proxied path's first segment
        "http://../x",
        "http://%2e%2e/x",  # decoded as `..`
        "http://example.com//x",  # a native path a browser would read as another host (`//x`)
        "http://example.com//evil.com/x",
        "relative/x",
        "",
    ],
)
def test_fallback(iri: str) -> None:
    """Anything else gets `/{RESERVED_PREFIX}/iri?iri={percent-encoded IRI}`, its fragment in the query."""
    assert url(iri) == fallback(iri)


def test_fallback_protocol_relative_under_base_path() -> None:
    """A native URL path that would start with `//`, relative to `BASE_URL`'s path, gets the fallback."""
    assert url("http://example.com/sub//evil.com/x", "http://example.com/sub") == fallback(
        "http://example.com/sub//evil.com/x"
    )
    assert url("http://example.com/sub/x//y", "http://example.com/sub") == EntityURL("/x//y", None)


def test_fallback_encoding() -> None:
    """The fallback URL percent-encodes the whole IRI, non-ASCII as UTF-8, under the configured prefix."""
    assert url("urn:x:é#a b", prefix="_site") == EntityURL("/_site/iri?iri=urn%3Ax%3A%C3%A9%23a%20b", None)


@pytest.mark.parametrize(
    ("iri", "base"),
    [
        ("http://example.com/_browl", BASE),
        ("http://example.com/_browl/admin", BASE),
        ("https://example.com/_browl/x#y", BASE),
        ("http://example.com/%5Fbrowl/x", BASE),  # percent-encoded, as a router decodes it
        ("http://example.com/sub/_browl/x", HttpUrl("http://example.com/sub/")),  # under BASE_URL's path
        ("http://_browl/x", BASE),  # proxied: a host that starts with the prefix
        ("http://_BROWL/x", BASE),
        ("http://example.com/_browl%2Fx", BASE),  # a router decodes `%2F` to `/`
    ],
)
def test_reserved_prefix(iri: str, base: HttpUrl) -> None:
    """An IRI whose native or proxied URL would be under the reserved prefix gets the fallback, marked reserved."""
    assert url(iri, base) == fallback(iri, reserved=True)


def test_reserved_prefix_configured() -> None:
    """The collision is with the configured prefix."""
    assert url("http://example.com/_browl/x", prefix="_site") == EntityURL("/_browl/x", None)
    assert url("http://example.com/_site/x", prefix="_site") == fallback(
        "http://example.com/_site/x", "_site", reserved=True
    )
    assert url("http://example.com/sub/_browl/x") == EntityURL("/sub/_browl/x", None)  # not at the root


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("/a|b^c", "/a%7Cb%5Ec"),  # escaped where raw
        ("/a%7Cb%5Ec", "/a%7Cb%5Ec"),  # existing escapes kept, not escaped again
        ("/a%7cb%5ec", "/a%7Cb%5Ec"),  # with their hex digits uppercased
        ("/a%7Cb^c", "/a%7Cb%5Ec"),  # mixed
        ("/a%zz|b", "/a%zz%7Cb"),  # a `%` not followed by two hex digits is kept
        ("/100%", "/100%"),
        ("/a%c|b", "/a%c%7Cb"),
        ("/a{b}\\c d", "/a%7Bb%7D%5Cc%20d"),
        ("/a:b@c!$&'()*+,;=d", "/a:b@c!$&'()*+,;=d"),  # what no browser escapes
        (b"/R%C3%A9s", "/R%C3%A9s"),
        ("/Rés".encode(), "/R%C3%A9s"),  # raw bytes, as a request's raw path has them
    ],
)
def test_uri_path(raw: str | bytes, expected: str) -> None:
    """A request's path is put in the form entity URLs are stored in, whichever characters a browser escaped (#229)."""
    assert uri_path(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("f{g|h}^i\\j", "f%7Bg%7Ch%7D%5Ei%5Cj"),
        ("f%7Bg%7Ch%7D%5Ei%5Cj", "f%7Bg%7Ch%7D%5Ei%5Cj"),  # existing escapes kept, not escaped again
        ("f%7Bg|h}^i%5Cj", "f%7Bg%7Ch%7D%5Ei%5Cj"),
        ("f%7bg%7ch", "f%7Bg%7Ch"),  # existing escapes' hex digits uppercased
        ("a#b?c/d", "a#b?c/d"),  # what a browser leaves as it is in a fragment
        ("50%", "50%"),  # a `%` not followed by two hex digits is kept
        ("a%zz{", "a%zz%7B"),
        ("Ünï", "%C3%9Cn%C3%AF"),  # non-ASCII, as UTF-8
    ],
)
def test_uri_fragment(raw: str, expected: str) -> None:
    """A fragment is put in the form entity URLs are stored in, whichever characters a browser escaped (#229)."""
    assert uri_fragment(raw) == expected


def test_base_url_path_escaped() -> None:
    """A native IRI under a `BASE_URL` whose path has `|`, which Pydantic keeps raw, is compared in URI form (#229)."""
    assert url("http://example.com/a|b/x", HttpUrl("http://example.com/a|b/")) == EntityURL("/x", None)


@pytest.mark.parametrize("iri", ["http://example.com/.well-known/x", "http://example.com/%2Ewell-known/x"])
def test_well_known(iri: str) -> None:
    """Check that an IRI whose path is where the web keeps a site's metadata gets the fallback URL."""
    assert url(iri) == fallback(iri)
