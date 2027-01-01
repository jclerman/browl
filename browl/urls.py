"""The IRI → URL mapping (DESIGN.md §2.3): the path and fragment of each entity's page on the site.

Paths are relative to `BASE_URL`, and in URI form, as a link's `href` or a request's raw path has them: an IRI's
non-ASCII characters, and the ASCII ones any browser would escape, are percent-encoded as UTF-8 (RFC 3987 §3.1), and its
existing percent-escapes are kept, with their hex digits uppercased (RFC 3986 §6.2.2.1). Requests' paths and fragments
are put in the same form before they're looked up (`uri_path`, `uri_fragment`), so a URL is found whichever characters
the browser escaped (#229).
"""

import re
import urllib.parse
from dataclasses import dataclass

from pydantic import HttpUrl
from pydantic_core import Url, ValidationError

from browl import caches
from browl.iris import IRI_PARTS

FALLBACK_PATH = "iri"
"""The fallback route's path under the reserved prefix (DESIGN.md §2.13)."""

WELL_KNOWN_PATH = ".well-known"
"""The first path segment that the web reserves for a site's metadata (RFC 8615), such as browl's for AI assistants
(`browl.oauth`), so no entity's page has it."""

_DEFAULT_PORTS = {"http": 80, "https": 443}

# The printable ASCII characters any browser escapes in a URL's path and in its fragment: the WHATWG URL standard's
# percent-encode sets, and some more (DESIGN.md §2.3, #229). So browsers send a URL in this form unchanged. Everything
# else in printable ASCII stays as it is, `%` included; control and non-ASCII characters are escaped.
_ESCAPED_IN_PATH = ' "#<>?^`{|}\\'
_ESCAPED_IN_FRAGMENT = ' "<>\\^`{|}'
_ALWAYS_SAFE = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.-~"  # never escaped by `quote`
_PATH_SAFE = "".join(chr(c) for c in range(0x21, 0x7F) if chr(c) not in _ESCAPED_IN_PATH + _ALWAYS_SAFE)
_FRAGMENT_SAFE = "".join(chr(c) for c in range(0x21, 0x7F) if chr(c) not in _ESCAPED_IN_FRAGMENT + _ALWAYS_SAFE)
# Without `%`, as an existing escape's hex digits may need uppercasing.
_PATH_AS_IS = re.compile(f"[{re.escape(_ALWAYS_SAFE + _PATH_SAFE.replace('%', ''))}]*")
_ESCAPE = re.compile(r"%[0-9A-Fa-f]{2}")
_DOT_SEGMENT = re.compile(r"(?:\.|%2e){1,2}", re.IGNORECASE)


@dataclass(frozen=True)
class EntityURL:
    """An entity's URL on the site.

    Attributes:
        path: The URL's path, from the site's root (`BASE_URL`), in URI form. For a fallback URL, the path and query
            string: `/{RESERVED_PREFIX}/iri?iri={the percent-encoded IRI}`.
        fragment: The fragment of a hash IRI's URL, in URI form; None for any other, and for every fallback URL, whose
            query holds the whole IRI.
        reserved: Whether the IRI got the fallback URL because the URL another rule gives it would be under the reserved
            prefix (O-3).
    """

    path: str
    fragment: str | None
    reserved: bool = False


class URLMapper:
    """Maps IRIs to their URLs on a site (DESIGN.md §2.3), with `BASE_URL` parsed once.

    Args:
        base_url: The site's `BASE_URL`, normalized as Pydantic normalizes it.
        reserved_prefix: The first path segment of the service's own pages (`RESERVED_PREFIX`).
    """

    def __init__(self, base_url: HttpUrl, reserved_prefix: str) -> None:
        """Keep `BASE_URL`'s host, port and path, as an IRI's are compared with them."""
        self.reserved_prefix = reserved_prefix
        self._host = base_url.host
        self._port = None if base_url.port == _DEFAULT_PORTS[base_url.scheme] else base_url.port
        self._path = uri_path(base_url.path).rstrip("/") if base_url.path else ""

    def __call__(self, iri: str) -> EntityURL:
        """Return an IRI's URL on the site (DESIGN.md §2.3), by the first rule that applies.

        1. Native: an `http` or `https` IRI whose host and port are `BASE_URL`'s, and whose path is under `BASE_URL`'s,
           gets that path, less `BASE_URL`'s.
        2. Proxied: any other `http` or `https` IRI, unless it has user info or a port other than its scheme's default,
           gets `/{host}{path}`; the host is normalized as `BASE_URL`'s is (lowercased, non-ASCII in punycode).
        3. Fallback: any other IRI gets `/{RESERVED_PREFIX}/iri?iri={the percent-encoded IRI}`. So do IRIs with a query
           string, even an empty one; with an empty fragment, which a URL can't be told apart from no fragment by; with
           an IP literal host (`[::1]`) unless native; whose URL path would have a `.` or `..` segment, from the IRI's
           path or a proxied host such as `..`, which a browser would resolve away; whose native URL path would start
           with `//`, which a browser would read as another host; with a host that isn't valid; and whose native or
           proxied URL would be under the reserved prefix: its first path segment, percent-decoded as a router decodes
           it, is `RESERVED_PREFIX`. Likewise if that segment is `WELL_KNOWN_PATH`.

        IRIs are compared with `BASE_URL` in URI form (RFC 3987 §3.1): the scheme and host case-insensitively, after the
        host is normalized, and the path exactly. `http` and `https` aren't told apart, so the two forms of an IRI share
        a URL (U-15). An empty path is read as `/`. A hash IRI's fragment is kept apart, in URI form; the rules apply to
        the rest of it.
        """
        match = IRI_PARTS.fullmatch(iri)
        if match is None or (authority := match["authority"]) is None or match["query"] is not None:
            return self._fallback(iri)
        scheme = match["scheme"].lower()
        fragment = match["fragment"]
        if scheme not in _DEFAULT_PORTS or fragment == "" or "@" in authority:
            return self._fallback(iri)
        host, port = _split_authority(authority, _DEFAULT_PORTS[scheme])
        if host is None or port == -1:
            return self._fallback(iri)
        path = match["path"]
        if not _PATH_AS_IS.fullmatch(path):  # most paths need no escaping, and this is quicker to check
            path = uri_path(path)
        path = path or "/"
        if host == self._host and port == self._port and (path == self._path or path.startswith(self._path + "/")):
            url_path = path[len(self._path) :] or "/"
            if url_path.startswith("//"):  # a protocol-relative URL, to another host
                return self._fallback(iri)
        elif port is None and not host.startswith("["):
            url_path = f"/{host}{path}"
        else:
            return self._fallback(iri)
        # In the path, or the host; a dot segment starts with `.` or `%` after a `/`, which most paths lack.
        if ("/." in url_path or "/%" in url_path) and any(
            _DOT_SEGMENT.fullmatch(segment) for segment in url_path.split("/")
        ):
            return self._fallback(iri)
        first_segment = urllib.parse.unquote(url_path).split("/", 2)[1]
        if first_segment == self.reserved_prefix:
            return self._fallback(iri, reserved=True)
        if first_segment == WELL_KNOWN_PATH:
            return self._fallback(iri)
        return EntityURL(url_path, None if fragment is None else uri_fragment(fragment))

    def _fallback(self, iri: str, reserved: bool = False) -> EntityURL:
        return EntityURL(fallback_path(self.reserved_prefix, iri), None, reserved)


def fallback_path(reserved_prefix: str, iri: str) -> str:
    """Return an IRI's fallback URL, the path and query string `/{RESERVED_PREFIX}/iri?iri={percent-encoded IRI}`."""
    return f"/{reserved_prefix}/{FALLBACK_PATH}?iri={urllib.parse.quote(iri, safe='')}"


def _split_authority(authority: str, default_port: int) -> tuple[str | None, int | None]:
    """Return an authority's normalized host and port.

    The host is None if it isn't a valid one. The port is None if absent, empty or the scheme's default; -1 if it isn't
    a number.
    """
    if authority.startswith("["):  # an IP literal, whose address has colons
        end = authority.find("]") + 1
        host, rest = authority[:end], authority[end:]
        if not end or (rest and not rest.startswith(":")):
            return None, -1
        port = rest[1:]
    else:
        host, _, port = authority.partition(":")
    if port and not (port.isascii() and port.isdigit()):
        return None, -1
    number = int(port) if port else None
    return _normalize_host(host), None if number in (None, default_port) else number


@caches.lru_cache(maxsize=4096)
def _normalize_host(host: str) -> str | None:
    """Return a host as Pydantic normalizes `BASE_URL`'s (WHATWG URL host parsing), or None if it isn't a valid one."""
    if not host:
        return None
    try:
        return Url(f"http://{host}/").host
    except ValidationError:
        return None


def uri_path(path: str | bytes) -> str:
    """Return a URL path, an IRI's or a request's raw one, in the URI form entity URLs are stored in (DESIGN.md §2.3).

    Control and non-ASCII characters, as UTF-8 if given as text, and the printable ASCII ones any browser escapes, are
    percent-encoded; existing percent-escapes are kept, with their hex digits uppercased.
    """
    return _upper_escapes(urllib.parse.quote(path, safe=_PATH_SAFE))


def uri_fragment(fragment: str | bytes) -> str:
    """Return a URL fragment in the URI form entity URLs are stored in, as `uri_path` does a path (DESIGN.md §2.3)."""
    return _upper_escapes(urllib.parse.quote(fragment, safe=_FRAGMENT_SAFE))


def _upper_escapes(text: str) -> str:
    """Return text in URI form with its percent-escapes' hex digits uppercased, so `%7c` and `%7C` match."""
    return _ESCAPE.sub(lambda match: match[0].upper(), text) if "%" in text else text
