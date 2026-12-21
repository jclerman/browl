"""The RDF formats entities' and the ontology's RDF are served in (U-23), and the choice among them by `Accept`.

One table, `FORMAT_SPECS`, so content negotiation, the pages' links and the downloads agree (DESIGN.md §2.8, RDF).
"""

from dataclasses import dataclass
from enum import StrEnum

import mimeparse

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
    RDF_XML = "rdfxml"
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

FORMATS_DOC = "; ".join(f"`{format_}`, {spec.label} (`{spec.media_type}`)" for format_, spec in FORMAT_SPECS.items())
"""Each format's `format` value, name and media type, for the API's docs: "`ttl`, Turtle (`text/turtle`); …"."""


@dataclass(frozen=True)
class Alternate:
    """A link to a page's subject's RDF in a format: in its RDF menu, `<link rel="alternate">` and `Link` header."""

    format: RdfFormat
    href: str

    @property
    def spec(self) -> FormatSpec:
        """The format's spec."""
        return FORMAT_SPECS[self.format]


def alternate(url: str, format_: RdfFormat) -> Alternate:
    """Return the link to a format: the URL with its `format` parameter.

    >>> alternate("/x?iri=a", RdfFormat.RDF_XML).href
    '/x?iri=a&format=rdfxml'
    """
    return Alternate(format_, with_query(url, [("format", format_)]))


def alternates(url: str) -> list[Alternate]:
    """Return a link to each format, in `FORMAT_SPECS`' order (`alternate`)."""
    return [alternate(url, format_) for format_ in FORMAT_SPECS]


def link_header(links: list[Alternate]) -> str:
    """Return a `Link` header naming each link as an alternate of its media type.

    >>> link_header(alternates("/x")[:1])
    '</x?format=ttl>; rel="alternate"; type="text/turtle"'
    """
    return ", ".join(f'<{link.href}>; rel="alternate"; type="{link.spec.media_type}"' for link in links)


def negotiate(accept: str) -> RdfFormat | None:
    """Return the RDF format an `Accept` header prefers to HTML; None if it prefers HTML, or ranks them the same.

    `mimeparse.best_match` ranks by quality, then by how specific the matching range is, then by `_NEGOTIATED`'s
    order, so HTML wins ties, and Turtle among the formats: no header, `*/*` and browsers' usual headers get pages. The
    header is lowercased first, as media types are case-insensitive and mimeparse compares them as given. A header it
    can't parse gets the page.

    Examples:
        >>> negotiate("text/turtle"), negotiate("text/html,application/xhtml+xml,*/*;q=0.8"), negotiate("*/*")
        (<RdfFormat.TURTLE: 'ttl'>, None, None)
        >>> negotiate("application/rdf+xml;q=0.9, text/turtle;q=0.5, text/html;q=0.1")
        <RdfFormat.RDF_XML: 'rdfxml'>
    """
    try:
        best = mimeparse.best_match(_NEGOTIATED, accept.lower())
    except mimeparse.MimeTypeParseException:
        return None
    return _BY_MEDIA_TYPE.get(best)


_BY_MEDIA_TYPE = {spec.media_type: format_ for format_, spec in FORMAT_SPECS.items()}
"""Each format by its media type."""

_NEGOTIATED = [*reversed(_BY_MEDIA_TYPE), HTML_MEDIA_TYPE]
"""The media types negotiation chooses among, least preferred first, as `mimeparse.best_match` takes them: HTML last,
and Turtle, the first in `FORMAT_SPECS`, last of the formats."""
