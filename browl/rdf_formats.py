"""The RDF formats an entity's or the ontology's RDF is served in (U-23), and the choice among them by `Accept`.

One table, `FORMAT_SPECS`, gives each format's media type, file suffix and its names in rdflib and Jena's `riot`, so
content negotiation, the pages' links and the downloads agree (DESIGN.md §2.8, RDF).
"""

from dataclasses import dataclass
from enum import StrEnum

from python_multipart.multipart import parse_options_header

from browl.documented import Documented
from browl.enums import FileSyntax
from browl.upload import STORED_SUFFIXES

HTML_MEDIA_TYPE = "text/html"
"""The media type of the pages, which content negotiation prefers when `Accept` ranks it as high as any RDF format."""


class RdfFormat(Documented, StrEnum):
    """An RDF format an entity's or the ontology's RDF can be had in, as its URLs' `format` parameter names it.

    Attributes:
        TURTLE: Turtle, `text/turtle`.
        RDF_XML: RDF/XML, `application/rdf+xml`.
        N_TRIPLES: N-Triples, `application/n-triples`.
        JSON_LD: JSON-LD, `application/ld+json`.
    """

    TURTLE = "ttl"
    RDF_XML = "rdf"
    N_TRIPLES = "nt"
    JSON_LD = "jsonld"


@dataclass(frozen=True)
class FormatSpec:
    """What an RDF format is called, and how it's served and written.

    Attributes:
        label: Its name, as the pages show it.
        media_type: Its media type, as registered.
        suffix: The suffix of a file in it: a stored file's, for the syntaxes an upload can be in.
        rdflib_name: rdflib's name for it, to serialize an entity's triples.
        riot_name: Jena `riot`'s name for it, to convert the ontology.
        syntax: The upload syntax it is, if it's one.
    """

    label: str
    media_type: str
    suffix: str
    rdflib_name: str
    riot_name: str
    syntax: FileSyntax | None = None


FORMAT_SPECS = {
    RdfFormat.TURTLE: FormatSpec(
        "Turtle", "text/turtle", STORED_SUFFIXES[FileSyntax.TURTLE], "turtle", "turtle", FileSyntax.TURTLE
    ),
    RdfFormat.RDF_XML: FormatSpec(
        "RDF/XML", "application/rdf+xml", STORED_SUFFIXES[FileSyntax.RDF_XML], "xml", "rdfxml", FileSyntax.RDF_XML
    ),
    RdfFormat.N_TRIPLES: FormatSpec("N-Triples", "application/n-triples", ".nt", "nt", "nt"),
    RdfFormat.JSON_LD: FormatSpec("JSON-LD", "application/ld+json", ".jsonld", "json-ld", "jsonld"),
}
"""Each RDF format's spec, in the order the pages list them: Turtle first, and first among equals in negotiation."""


@dataclass(frozen=True)
class Alternate:
    """A link to an RDF form of a page's subject, for its RDF menu, `<link rel="alternate">` and `Link` header.

    Attributes:
        format: The format.
        label: The format's name (`FormatSpec.label`).
        media_type: The format's media type.
        href: The root-relative link.
    """

    format: RdfFormat
    label: str
    media_type: str
    href: str


def alternates(href: str, separator: str = "?") -> list[Alternate]:
    """Return a link to each format: `href` with its `format` parameter, joined with `separator` (`?` or `&`).

    >>> [each.href for each in alternates("/x", "?")][:2]
    ['/x?format=ttl', '/x?format=rdf']
    """
    return [
        Alternate(format_, spec.label, spec.media_type, f"{href}{separator}format={format_}")
        for format_, spec in FORMAT_SPECS.items()
    ]


def link_header(links: list[Alternate]) -> str:
    """Return a `Link` header naming each link as an alternate of its media type.

    >>> link_header(alternates("/x")[:1])
    '</x?format=ttl>; rel="alternate"; type="text/turtle"'
    """
    return ", ".join(f'<{link.href}>; rel="alternate"; type="{link.media_type}"' for link in links)


def negotiate(accept: str | None) -> RdfFormat | None:
    """Return the RDF format an `Accept` header prefers to HTML; None if it prefers HTML, or ranks them the same.

    Each media type gets the quality of the most specific range that matches it (`type/subtype`, then `type/*`, then
    `*/*`), or 0 if none does. HTML wins ties, so no header, `*/*` and browsers' usual headers get pages; of RDF
    formats, the first in `FORMAT_SPECS` does. An entry whose quality isn't a number from 0 to 1 is ignored.

    Examples:
        >>> negotiate("text/turtle"), negotiate("text/html,application/xhtml+xml,*/*;q=0.8"), negotiate("*/*")
        (<RdfFormat.TURTLE: 'ttl'>, None, None)
        >>> negotiate("application/rdf+xml;q=0.9, text/turtle;q=0.5, text/html;q=0.1")
        <RdfFormat.RDF_XML: 'rdf'>
    """
    ranges: dict[str, float] = {}
    for element in (accept or "").split(","):
        value, params = parse_options_header(element)
        media_range = value.decode("latin-1").strip().lower()
        try:
            quality = float(params.get(b"q", b"1"))
        except ValueError:
            continue
        if media_range.count("/") == 1 and 0 <= quality <= 1:
            ranges.setdefault(media_range, quality)  # the first of repeated ranges
    if not ranges:
        return None

    def quality_of(media_type: str) -> float:
        kind = media_type.partition("/")[0]
        for media_range in (media_type, f"{kind}/*", "*/*"):
            if media_range in ranges:
                return ranges[media_range]
        return 0.0

    html = quality_of(HTML_MEDIA_TYPE)
    best = max(FORMAT_SPECS, key=lambda format_: quality_of(FORMAT_SPECS[format_].media_type))  # the first of equals
    return best if quality_of(FORMAT_SPECS[best].media_type) > html else None


def format_of(syntax: FileSyntax) -> RdfFormat | None:
    """Return the RDF format a stored file's syntax is; None for OWL Functional Syntax, which isn't RDF."""
    return next((format_ for format_, spec in FORMAT_SPECS.items() if spec.syntax is syntax), None)
