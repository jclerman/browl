"""What an IRI is: RFC 3987's grammar, and an IRI's parts.

`is_iri` is the one rule for the IRIs browl accepts: `browl.rdf.IRI` checks its values by it, and the imports stage
checks every IRI of a loaded document (DESIGN.md §2.4, "IRIs"). DESIGN.md §2.2 says why it's browl's own.
"""

import re
from ipaddress import AddressValueError, IPv6Address

IRI_EXAMPLES = (
    "https://schema.org/Person",
    "http://www.w3.org/2004/02/skos/core#Concept",
    "http://www.wikidata.org/entity/Q42",
    "urn:isbn:0451450523",
)
"""The examples the API's docs give of an IRI, of its common forms."""

# RFC 3986 appendix B, with the scheme required; DOTALL, so a newline can't end a part early.
IRI_PARTS = re.compile(
    r"(?P<scheme>[^:/?#]+):(?://(?P<authority>[^/?#]*))?(?P<path>[^?#]*)(?P<query>\?[^#]*)?(?:#(?P<fragment>.*))?",
    re.DOTALL,
)
"""An absolute IRI's parts, as `fullmatch` finds them; it doesn't check them (`is_iri`)."""

# RFC 3987 §2.2's grammar, by its rules' names. Each is the inside of a character class, except `_PCT_ENCODED`.

# The non-ASCII characters allowed anywhere: all but controls, surrogates, private-use characters, noncharacters,
# U+FFF0 to U+FFFD (specials, such as the replacement character) and U+E0000 to U+E0FFF (tags and the like).
_UCSCHAR = (
    "\u00a0-\ud7ff\uf900-\ufdcf\ufdf0-\uffef"
    + "".join(f"{chr(plane << 16)}-{chr((plane << 16) + 0xFFFD)}" for plane in range(1, 14))
    + "\U000e1000-\U000efffd"
)
# Private-use characters (Unicode's category Co), which only a query may hold.
_IPRIVATE = "\ue000-\uf8ff\U000f0000-\U000ffffd\U00100000-\U0010fffd"
# Characters with no special meaning, which never need escaping.
_IUNRESERVED = r"A-Za-z0-9\-._~" + _UCSCHAR
# Punctuation that a scheme may give a meaning within a part, such as `&` between a query's parameters.
_SUB_DELIMS = "!$&'()*+,;="
# A percent-escape: one byte, in hex.
_PCT_ENCODED = "%[0-9A-Fa-f]{2}"


def _chars(also: str = "") -> str:
    """Return the pattern of a run of the characters any part of an IRI allows, and those in `also`.

    It's possessive, so that a long run takes no memory to backtrack: what follows one never starts with its characters.
    """
    return f"(?:[{_IUNRESERVED}{_SUB_DELIMS}{also}]++|{_PCT_ENCODED})*+"


_IRI = re.compile(
    rf"""
    [A-Za-z][A-Za-z0-9+.\-]* :                      # scheme
    (?: //
        (?: {_chars(":")} @ )?                      # user info
        (?: \[ (?P<ipv6> [0-9A-Fa-f:.]+ ) \]        # host: an IPv6 address, which `is_iri` checks,
          | {_chars()} )                            #   or a name or IPv4 address
        (?: : [0-9]* )?                             # port
        (?= [/?\#] | \Z )                           #   then the path is empty or starts with a slash
      | (?! // )                                    # or no host, and the path can't start with two
    )
    {_chars(":@/")}                                 # path
    (?: \? {_chars(":@/?" + _IPRIVATE)} )?          # query
    (?: \# {_chars(":@/?")} )?                      # fragment
    """,
    re.VERBOSE,
)


def is_iri(value: str) -> bool:
    """Return whether a string is an absolute IRI, with or without a fragment (RFC 3987's `IRI`)."""
    match = _IRI.fullmatch(value)
    if match is None:
        return False
    if (address := match["ipv6"]) is not None:
        try:
            IPv6Address(address)
        except AddressValueError:
            return False
    return True


def path_and_fragment(iri: str) -> tuple[str, str]:
    """Return an IRI's path and fragment, each empty if absent; both are, if the string has no scheme.

    `urllib.parse.urlsplit` raises `ValueError` for some valid IRIs, by their hosts' characters.

    Examples:
        >>> path_and_fragment("http://example.org/onto#Foo"), path_and_fragment("urn:x:y")
        (('/onto', 'Foo'), ('x:y', ''))
    """
    parts = IRI_PARTS.fullmatch(iri)
    return ("", "") if parts is None else (parts["path"], parts["fragment"] or "")
