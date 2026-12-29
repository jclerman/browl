"""The annotation values pre-caching hook (P-42): the `annotation_value`, `search_property` and `sub_property` tables.

Every literal value of each annotation property, for search (DESIGN.md §2.6, Every annotation property), and each
property's kind: name-like, searched by the lane index, or prose, for a full-text index (P-46).
"""

import bisect
import functools
import itertools
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass

from browl.annotation_properties import BUILT_IN
from browl.enums import EntityType
from browl.fuseki import NamedQuery
from browl.names import curie, curie_prefixes, name_property_iris
from browl.precache.core import PreCacheContext, batched, hook
from browl.rdf import DC, DCTERMS, RDFS, XSD_STRING, Literal, Term

IAO = "http://purl.obolibrary.org/obo/IAO_"
SKOS = "http://www.w3.org/2004/02/skos/core#"
OBO_IN_OWL = "http://www.geneontology.org/formats/oboInOwl#"

LOOSE_SYNONYMS = (
    f"{OBO_IN_OWL}hasRelatedSynonym",
    f"{OBO_IN_OWL}hasBroadSynonym",
    f"{OBO_IN_OWL}hasNarrowSynonym",
)
"""The built-in properties of synonyms that needn't mean the same as the entity, so often name something else."""

LABEL_PROPERTIES = (
    f"{RDFS}label",
    f"{SKOS}prefLabel",
    f"{SKOS}altLabel",
    f"{SKOS}hiddenLabel",
    f"{OBO_IN_OWL}hasExactSynonym",
    *LOOSE_SYNONYMS,
    f"{IAO}0000111",  # editor preferred term
    f"{IAO}0000118",  # alternative label
)
"""The built-in label and synonym properties: name-like, and searched by default, with the name properties."""

PROSE_PROPERTIES = (
    f"{IAO}0000115",  # definition
    f"{IAO}0000112",  # example of usage
    f"{IAO}0000116",  # editor note
    f"{IAO}0000232",  # curator note
    f"{IAO}0000600",  # elucidation
    f"{RDFS}comment",
    f"{SKOS}definition",
    f"{SKOS}note",
    f"{SKOS}scopeNote",
    f"{SKOS}editorialNote",
    f"{SKOS}historyNote",
    f"{SKOS}changeNote",
    f"{SKOS}example",
    f"{DC}description",
    f"{DCTERMS}description",
    f"{DCTERMS}abstract",
)
"""The built-in prose properties: definitions, comments and notes."""

PROSE_WORDS = 8
"""A property not otherwise classified is prose if its median value has at least this many words. On HPO, Uberon,
NCBITaxon and RadLex, name-like properties have medians of at most 7 (research/P-88)."""

LONG_WORDS = 12
"""A property not otherwise classified is prose, too, if the 90th percentile of its values' words is over this: notes
that are mostly short, but not all. On the same ontologies, name-like properties' is at most 11, and labels' and
synonyms' 4 to 9."""

NAME_REUSE = 2
"""A name-like property is searched by default if its values are on fewer than this many entities each, on average:
names, IDs and synonyms tell entities apart, while categories, sources, dates of change and creators repeat. An entity
is an `entity` row, so a punned IRI counts once per type, and a value is its lexical form, whatever its language."""

PROPERTY_BATCH = 500
"""How many properties one query lists."""

ANNOTATION_VALUES = NamedQuery(
    "annotation-values",
    f"""SELECT ?entity ?property ?value
WHERE {{
  VALUES ?property {{ $properties }}
  ?entity ?property ?value .
  FILTER (isIRI(?entity) && isLiteral(?value) && (lang(?value) != "" || datatype(?value) = <{XSD_STRING}>))
}}""",
)
"""Every string or language-tagged value, on an IRI, of some properties (`$properties`: their IRIs, in `<>`)."""

SUB_PROPERTIES = NamedQuery(
    "super-properties",
    """SELECT ?sub ?property
WHERE {
  VALUES ?sub { $properties }
  ?sub rdfs:subPropertyOf+ ?property .
  FILTER (isIRI(?property) && ?sub != ?property)
}""",
)
"""Some properties' super-properties (`$properties`: their IRIs, in `<>`), transitively, through a property path, which
reaches each once however they cycle. Object properties' hierarchies, whose closure can be large, aren't read."""

NAMING_PROPERTIES = NamedQuery(
    "naming-properties",
    """SELECT ?property
WHERE {
  VALUES ?name { $properties }
  ?property rdfs:subPropertyOf+ ?name .
  FILTER isIRI(?property)
}""",
)
"""The name properties' (`$properties`: their IRIs, in `<>`) sub-properties, transitively, of any kind, as the names
hook reads their values too (`browl.precache.names.NAME_VALUES`): FOAF's `foaf:name`, say, is a data property."""


@hook("name_properties", "extra_prefixes")
async def annotation_values(context: PreCacheContext) -> None:
    """Fill `annotation_value`, `search_property` and `sub_property` (DESIGN.md §2.6, Every annotation property).

    The values come from bulk queries (`queries`), over the imports too; a value on an IRI that isn't a declared
    entity's is left out, and one asserted with several properties is stored once for each, under the property it's
    asserted with: entailment is search's, at query time. Each property is classified (`classify`). The entities hook
    must run first: `entity` has the annotation properties, declared or not.
    """
    names = name_property_iris(context.job.settings)
    listed = dict.fromkeys([*BUILT_IN, *names, *await context.db.run(annotation_properties)])
    if names:
        naming = NAMING_PROPERTIES.filled({"$properties": _iris(names)})
        async with context.bulk_select(naming) as stream:
            listed.update(dict.fromkeys([str(iri) async for (iri,) in stream]))
    words: defaultdict[str, Counter[int]] = defaultdict(Counter)
    await context.db.run(create_staging)
    for values, subs in queries(listed):
        async with context.bulk_select(values) as stream:
            columns = tuple(stream.variables.index(name) for name in ("entity", "property", "value"))
            async for batch in batched(stream):
                await context.db.run(functools.partial(_stage, batch, columns, words))
        async with context.bulk_select(subs) as stream:
            columns = tuple(stream.variables.index(name) for name in ("sub", "property"))
            async for batch in batched(stream):
                await context.db.run(functools.partial(_stage_sub_properties, batch, columns))
    prefixes = curie_prefixes(context.job.prefixes, context.job.settings.extra_prefixes)
    await context.db.run(functools.partial(fill_staged, names, words, prefixes))
    await context.db.create_indexes("search_property")
    await context.db.create_indexes("annotation_value")


def annotation_properties(connection: sqlite3.Connection) -> list[str]:
    """Return the IRIs of the ontology's annotation properties, declared or not (U-55), sorted."""
    rows = connection.execute("SELECT iri FROM entity WHERE type = ? ORDER BY iri", (EntityType.ANNOTATION_PROPERTY,))
    return [iri for (iri,) in rows]


def queries(properties: Iterable[str]) -> Iterator[tuple[NamedQuery, NamedQuery]]:
    """Yield the queries for properties' values (`ANNOTATION_VALUES`) and super-properties (`SUB_PROPERTIES`), in pairs.

    Each pair is for a batch of the properties, whose IRIs must be distinct.
    """
    for batch in itertools.batched(properties, PROPERTY_BATCH):
        listed = {"$properties": _iris(batch)}
        yield ANNOTATION_VALUES.filled(listed), SUB_PROPERTIES.filled(listed)


def _iris(properties: Iterable[str]) -> str:
    return " ".join(f"<{iri}>" for iri in properties)


@dataclass(frozen=True)
class Stats:
    """A property's values, as `classify` weighs them.

    Attributes:
        words: How many values have each word count, as fetched: on IRIs that aren't declared entities' too.
        values: How many values it has, on declared entities.
        unique: How many distinct values (lexical forms) those are.
        uses: How many (entity, lexical form) pairs those are: a value in two languages on one entity is one use.
    """

    words: Counter[int]
    values: int
    unique: int
    uses: int


def classify(
    names: Sequence[str], stats: Mapping[str, Stats], supers: Mapping[str, Collection[str]]
) -> dict[str, tuple[bool, bool]]:
    """Return each property's kind, as (prose, searched by default), by DESIGN.md §2.6, Which is which.

    A property with values: a name property is name-like and searched by default; else a built-in prose property is
    prose; else a built-in label or synonym property (`LABEL_PROPERTIES`) is name-like and searched by default; else a
    sub-property of a name or label property is name-like; else a property is prose if its values are long
    (`_long`), and name-like if not. A name-like property is searched by default if its values are on fewer
    than `NAME_REUSE` entities each, on average: so names, IDs and synonyms are, whatever the ontology calls them.

    A property without values is classified too if it's a name, label or synonym property, so a default search reaches
    its sub-properties' values, or a super-property of one with values, so it can be chosen for them: name-like unless
    each of those is prose, and searched by default if each of those is, so choosing it adds none that isn't.

    Args:
        names: The name properties' IRIs.
        stats: Each property with values' statistics, by IRI.
        supers: Each property's super-properties, transitively, by IRI.
    """
    labels = {*names, *LABEL_PROPERTIES}
    kinds: dict[str, tuple[bool, bool]] = {}
    for iri, found in stats.items():
        if iri in labels:
            kinds[iri] = (False, True)
        elif iri in PROSE_PROPERTIES or (not labels.intersection(supers.get(iri, ())) and _long(found.words)):
            kinds[iri] = (True, False)
        else:
            kinds[iri] = (False, found.uses < NAME_REUSE * found.unique)
    ancestors: defaultdict[str, list[tuple[bool, bool]]] = defaultdict(list)
    for iri, kind in list(kinds.items()):
        for ancestor in supers.get(iri, ()):
            ancestors[ancestor].append(kind)
    for iri in labels:
        kinds.setdefault(iri, (False, True))
    for iri, below in ancestors.items():
        prose = iri in PROSE_PROPERTIES or all(sub_prose for sub_prose, _ in below)
        kinds.setdefault(iri, (prose, not prose and all(default for _, default in below)))
    return kinds


def _long(words: Counter[int]) -> bool:
    """Return whether values with these word counts are prose, by their median or their 90th percentile."""
    return median(words) >= PROSE_WORDS or percentile(words, 90) > LONG_WORDS


def percentile(counts: Counter[int], percent: int) -> int:
    """Return a percentile, by nearest rank, of the numbers a histogram counts: `percent` % of them are at most it.

    Examples:
        >>> percentile(Counter({1: 9, 20: 1}), 90), percentile(Counter({1: 8, 20: 2}), 90)
        (1, 20)
    """
    total = counts.total()
    if not total:
        raise ValueError("no numbers")
    rank = -(-total * percent // 100)
    ordered = sorted(counts)
    return ordered[bisect.bisect_left(list(itertools.accumulate(counts[number] for number in ordered)), rank)]


def median(counts: Counter[int]) -> float:
    """Return the median of the numbers a histogram counts (how many times each occurs), without listing them.

    Examples:
        >>> median(Counter({1: 3, 10: 1}))
        1.0
        >>> median(Counter({2: 1, 5: 1}))
        3.5
    """
    total = counts.total()
    if not total:
        raise ValueError("no numbers")
    ordered = sorted(counts)
    cumulative = list(itertools.accumulate(counts[number] for number in ordered))

    def at(index: int) -> int:
        return ordered[bisect.bisect_right(cumulative, index)]

    return (at((total - 1) // 2) + at(total // 2)) / 2


def create_staging(connection: sqlite3.Connection) -> None:
    """Create the temporary tables the hook's queries' rows are staged in: `value_staging` and `sub_staging`."""
    connection.execute(
        "CREATE TEMP TABLE value_staging (iri TEXT NOT NULL, property TEXT NOT NULL, value TEXT NOT NULL,"
        " language TEXT)"
    )
    connection.execute("CREATE TEMP TABLE sub_staging (sub TEXT NOT NULL, property TEXT NOT NULL)")


def _stage(
    batch: list[tuple[Term | None, ...]],
    columns: tuple[int, ...],
    words: defaultdict[str, Counter[int]],
    connection: sqlite3.Connection,
) -> None:
    """Stage a batch of the values query's rows, counting each property's values' words."""
    entity, prop, value = columns
    rows = []
    for row in batch:
        literal = row[value]
        assert isinstance(literal, Literal)  # the query's filter
        iri = str(row[prop])
        words[iri][len(literal.value.split())] += 1
        rows.append((str(row[entity]), iri, literal.value, literal.language))
    connection.executemany("INSERT INTO value_staging VALUES (?, ?, ?, ?)", rows)


def _stage_sub_properties(
    batch: list[tuple[Term | None, ...]], columns: tuple[int, ...], connection: sqlite3.Connection
) -> None:
    sub, prop = columns
    connection.executemany("INSERT INTO sub_staging VALUES (?, ?)", [(str(row[sub]), str(row[prop])) for row in batch])


def fill_staged(
    names: Sequence[str],
    words: Mapping[str, Counter[int]],
    prefixes: Sequence[tuple[str, str]],
    connection: sqlite3.Connection,
) -> None:
    """Fill the tables from the staged rows: values by entity id, once for each type an IRI is declared with (punning).

    A property is kept if it has values on declared entities, is searched by default (a default search reaches its
    sub-properties' values even if it has none), or is a super-property of one with values (`classify`). One that isn't
    a declared entity gets its CURIE here, by the rule the names hook sets `entity.curie` by.

    Args:
        names: The name properties' IRIs.
        words: Each property's values' word counts, by IRI, as staged (`Stats.words`).
        prefixes: The CURIE prefixes, in the order an IRI takes them (`browl.names.curie_prefixes`).
        connection: The derived database, with the staging tables filled.
    """
    supers: defaultdict[str, set[str]] = defaultdict(set)
    for sub, prop in connection.execute("SELECT sub, property FROM sub_staging"):
        supers[sub].add(prop)
    every = dict.fromkeys([*words, *names, *LABEL_PROPERTIES, *(a for sub in words for a in supers.get(sub, ()))])
    connection.executemany(
        "INSERT INTO search_property (iri, prose, by_default, value_count) VALUES (?, 0, 0, 0)",
        [(iri,) for iri in sorted(every)],
    )
    # Grouped, as two triples can stage one row: their language tags differ only in case, or by a base direction.
    connection.execute(
        "INSERT INTO annotation_value (entity, property, value, language)"
        " SELECT entity.id, p.id, s.value, s.language"
        " FROM value_staging AS s JOIN entity ON entity.iri = s.iri JOIN search_property AS p ON p.iri = s.property"
        " GROUP BY entity.id, p.id, s.value, s.language ORDER BY entity.id"
    )
    stats = {
        iri: Stats(words[iri], values, unique, uses)
        for iri, values, unique, uses in connection.execute(
            "SELECT p.iri, sum(v.languages), count(DISTINCT v.value), count(*) FROM (SELECT property, value,"
            "  count(*) AS languages FROM annotation_value GROUP BY property, entity, value) AS v"
            " JOIN search_property AS p ON p.id = v.property GROUP BY v.property"
        )
    }
    kinds = classify(names, stats, supers)
    connection.executemany(
        "UPDATE search_property SET prose = ?, by_default = ?, value_count = ? WHERE iri = ?",
        [(prose, default, stats[iri].values if iri in stats else 0, iri) for iri, (prose, default) in kinds.items()],
    )
    connection.executemany("DELETE FROM search_property WHERE iri = ?", [(iri,) for iri in every if iri not in kinds])
    undeclared = connection.execute(
        "SELECT iri FROM search_property AS p WHERE NOT EXISTS (SELECT 1 FROM entity WHERE entity.iri = p.iri)"
    ).fetchall()
    connection.executemany(
        "UPDATE search_property SET curie = ? WHERE iri = ?", [(curie(iri, prefixes), iri) for (iri,) in undeclared]
    )
    connection.execute(
        "INSERT OR IGNORE INTO sub_property (property, sub)"
        " SELECT p.id, s.id FROM sub_staging JOIN search_property AS p ON p.iri = sub_staging.property"
        " JOIN search_property AS s ON s.iri = sub_staging.sub"
    )
    connection.execute("DROP TABLE value_staging")
    connection.execute("DROP TABLE sub_staging")
