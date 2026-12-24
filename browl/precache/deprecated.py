"""The deprecation pre-caching hook (P-39): `deprecated` in `entity` and `datatype`, by `owl:deprecated true`."""

import functools
import itertools
import logging
import sqlite3
from collections.abc import Iterable

from browl.precache.core import BATCH_ROWS, PreCacheContext, hook, sparql_file
from browl.rdf import RDF_PLAIN_LITERAL, XSD_BOOLEAN, XSD_STRING, Literal, Term

logger = logging.getLogger(__name__)

TRUE_BOOLEANS = frozenset({"true", "1"})
"""The lexical forms of an `xsd:boolean` true, case and surrounding whitespace ignored, as XSD collapses it."""

TRUE_STRING = "true"
"""The plain value some ontologies give `owl:deprecated` for true, case ignored."""

PLAIN_FORMS = {XSD_STRING: frozenset({TRUE_STRING}), RDF_PLAIN_LITERAL: frozenset({TRUE_STRING, f"{TRUE_STRING}@"})}
"""The plain true forms by datatype: `xsd:string`, and `rdf:PlainLiteral`, which the Annotations panel shows as one and
whose lexical form for a value without a language ends in `@`."""


@hook()
async def deprecated(context: PreCacheContext) -> None:
    """Mark deprecated each entity and datatype the ontology or its imports annotate `owl:deprecated` true (`is_true`).

    One bulk query (`deprecated.rq`) reads every `owl:deprecated` annotation assertion on an IRI; one on an axiom, whose
    subject is a blank node, isn't read. Deprecation is per IRI, so every pun of an IRI is marked. Runs after the
    entities hook.
    """
    iris: set[str] = set()
    async with context.bulk_select(sparql_file("deprecated.rq")) as stream:
        entity, value = (stream.variables.index(name) for name in ("entity", "value"))
        async for row in stream:
            if is_true(row[value]):
                iris.add(str(row[entity]))
    marked = 0
    for batch in itertools.batched(iris, BATCH_ROWS):
        marked += await context.db.run(functools.partial(mark_deprecated, batch))
    logger.info("%d entities are deprecated", marked)


def is_true(value: Term | None) -> bool:
    """Return whether a value of `owl:deprecated` is true: `"true"` or `"1"` as an `xsd:boolean`, or a plain `"true"`.

    Case is ignored, and a boolean's surrounding whitespace. A language-tagged string, an IRI or any other value isn't
    true.

    Examples:
        >>> is_true(Literal(" 1 ", XSD_BOOLEAN)), is_true(Literal("True")), is_true(Literal("false", XSD_BOOLEAN))
        (True, True, False)
    """
    if not isinstance(value, Literal):
        return False
    lexical = value.value.casefold()
    if value.datatype == XSD_BOOLEAN:
        return lexical.strip(" \t\n\r") in TRUE_BOOLEANS  # XSD's whitespace
    return lexical in PLAIN_FORMS.get(value.datatype, ())


def mark_deprecated(iris: Iterable[str], connection: sqlite3.Connection) -> int:
    """Mark the entities and datatypes with these IRIs deprecated, each of an IRI's types; other IRIs are ignored.

    Returns:
        How many it marked.
    """
    rows = [(iri,) for iri in iris]
    return sum(
        connection.executemany(f"UPDATE {table} SET deprecated = 1 WHERE iri = ?", rows).rowcount
        for table in ("entity", "datatype")
    )
