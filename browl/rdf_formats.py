"""The RDF formats entities' and the ontology's RDF are served in (U-23), and the choice among them by `Accept`.

One table, `FORMAT_SPECS`, so content negotiation, the pages' links and the downloads agree (DESIGN.md §2.8, RDF).
"""

from dataclasses import dataclass
from enum import StrEnum

from python_multipart.multipart import parse_options_header

from browl.documented import Documented
from browl.enums import FileSyntax
from browl.tabs import with_query
from browl.upload import STORED_SUFFIXES

HTML_MEDIA_TYPE = "text/html"
"""The pages' media type, which content negotiation chooses unless `Accept` ranks an RDF format higher."""


class RdfFormat(Documented, StrEnum):
    """An RDF format, as URLs' `format` parameter names it.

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
    """An RDF format's name on the pages, media type, file suffix, name in Jena's `riot`, and upload syntax if any."""

    label: str
    media_type: str
    suffix: str
    riot_name: str
    syntax: FileSyntax | None = None


FORMAT_SPECS = {
    RdfFormat.TURTLE: FormatSpec(
        "Turtle", "text/turtle", STORED_SUFFIXES[FileSyntax.TURTLE], "turtle", FileSyntax.TURTLE
    ),
    RdfFormat.RDF_XML: FormatSpec(
        "RDF/XML", "application/rdf+xml", STORED_SUFFIXES[FileSyntax.RDF_XML], "rdfxml", FileSyntax.RDF_XML
    ),
    RdfFormat.N_TRIPLES: FormatSpec("N-Triples", "application/n-triples", ".nt", "nt"),
    RdfFormat.JSON_LD: FormatSpec("JSON-LD", "application/ld+json", ".jsonld", "jsonld"),
}
"""Each format's spec, in the order the pages list them: Turtle first, and first among equals in negotiation."""


@dataclass(frozen=True)
class Alternate:
    """A link to a page's subject's RDF in a format: in its RDF menu, `<link rel="alternate">` and `Link` header."""

    format: RdfFormat
    href: str

    @property
    def spec(self) -> FormatSpec:
        """The format's spec."""
        return FORMAT_SPECS[self.format]


def alternates(url: str) -> list[Alternate]:
    """Return a link to each format: the URL with its `format` parameter.

    >>> [each.href for each in alternates("/x?iri=a")][:2]
    ['/x?iri=a&format=ttl', '/x?iri=a&format=rdf']
    """
    return [Alternate(format_, with_query(url, [("format", format_)])) for format_ in FORMAT_SPECS]


def link_header(links: list[Alternate]) -> str:
    """Return a `Link` header naming each link as an alternate of its media type.

    >>> link_header(alternates("/x")[:1])
    '</x?format=ttl>; rel="alternate"; type="text/turtle"'
    """
    return ", ".join(f'<{link.href}>; rel="alternate"; type="{link.spec.media_type}"' for link in links)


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

    def quality_of(media_type: str) -> float:
        kind = media_type.partition("/")[0]
        return next((ranges[each] for each in (media_type, f"{kind}/*", "*/*") if each in ranges), 0.0)

    best = max(FORMAT_SPECS, key=lambda format_: quality_of(FORMAT_SPECS[format_].media_type))  # the first of equals
    return best if quality_of(FORMAT_SPECS[best].media_type) > quality_of(HTML_MEDIA_TYPE) else None
