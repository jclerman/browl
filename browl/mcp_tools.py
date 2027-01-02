"""The MCP endpoint's tools: what AI assistants can ask of the ontology (U-61; DESIGN.md §2.13, MCP endpoint).

`TOOLS` is the one list of them: the endpoint serves them from it (`browl.mcp_endpoint`), and through that the public
page documents them (`browl.mcp_page`). A tool's docstring and its parameters' descriptions are what a model reads to
choose it and to fill in its arguments, so they're short, and say which tool comes next.

They read what the JSON API's routes do, by the same functions (`browl.api_reads`), but answer in shapes of their own:
small pages, only Manchester syntax for axioms, each entity named with its page's absolute URL
(`browl.pages.make_links_absolute`), and `omissions_and_tips` that say what was left out and how to get it. They check
neither access nor whether an ontology is served, as the endpoint does so before it runs one, and explains what they
raise.
"""

from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Annotated, Any, Literal

from fastapi import Request
from mcp.server.mcpserver import Context
from pydantic import BaseModel, Field

from browl.api_mentions import read_mentions
from browl.api_models import (
    AnnotationsPanel,
    AxiomCountKind,
    EntityAxioms,
    EntityHeader,
    EntityRef,
    EntityType,
    Hierarchy,
    HierarchyNode,
    IRIValue,
    LinkedEntity,
    ListedIndividual,
    MatchedBy,
    MentionedEntity,
    MentionMatchedBy,
    Mentions,
    MentionsRequest,
    NameConfidence,
    OWLEntityType,
    axiom_iris,
)
from browl.api_reads import (
    MAX_PAGE,
    ListParams,
    ListText,
    SearchParams,
    bad,
    page_past,
    read_child_page,
    read_entity_annotations,
    read_entity_axioms,
    read_entity_list,
    read_header,
    read_members,
    read_ontology,
    read_parents,
    read_root_page,
    read_search,
    read_subject_usage_page,
    read_usage_page,
)
from browl.documented import Documented
from browl.links import EntityLink
from browl.owl import Annotation as AxiomAnnotation
from browl.owl import AnyAxiom, manchester_text
from browl.pager import page_count
from browl.pages import cut_text, front_href, route_href
from browl.rdf import IRI
from browl.search import MAX_CHUNKS, MAX_OFFSET, SearchMatch, chunks, reorderable
from browl.tasks import task_group

type NoSubject = Literal["none"]
"""The type of `NO_SUBJECT`."""

MAX_TEXT_CHARS = 2_000
"""The longest text a tool gives of one annotation value or axiom; a longer one is cut short, and the result says so."""

MAX_SHOWN_ANNOTATIONS = 10
"""The most annotations a tool gives of one axiom, or of one annotation, as some have hundreds of sources."""

MAX_SHOWN_EQUIVALENTS = 10
"""The most equivalent classes a tool gives of one class."""

ONTOLOGY_ANNOTATIONS = 20
"""The most of the ontology's own annotations that `ontology_info` gives."""

SUBJECT_AXIOMS = 5
"""The most axioms `find_usages` gives of each entity that uses the one asked about."""

NO_SUBJECT: NoSubject = "none"
"""The `subject` of `find_usages` that asks for the usages with no single subject: no IRI, as it has no scheme."""


class Ref(Documented, BaseModel):
    """An entity that a result mentions.

    Attributes:
        iri: Its IRI, which other tools take.
        name: Its name, or its IRI if it has none.
        url: Its page on this site; null if it has none here.
    """

    iri: IRI
    name: str
    url: str | None


class Entity(Ref):
    """An entity, with what tells it from others of the same name.

    Attributes:
        curie: Its CURIE, a short form of its IRI, e.g. `UBERON:0000948`; null if it has none.
        types: What it is, e.g. `class`. An IRI can have several.
        deprecated: Whether the ontology marks it as deprecated (obsolete).
    """

    curie: str | None
    types: list[EntityType]
    deprecated: bool


class Result(Documented, BaseModel):
    """What every tool's result has.

    Attributes:
        omissions_and_tips: What this result leaves out or cuts short, and how to get it; and other tips on the call,
            such as that an argument was ignored. Empty if there are none.
    """

    omissions_and_tips: list[str]


class Paged(Result):
    """What a result given in pages has.

    Attributes:
        page: This page's number, from 1.
        next_page: The next page's number; null if this is the last.
        total: How many items all the pages have.
    """

    page: int
    next_page: int | None
    total: int


class AnnotationText(Documented, BaseModel):
    """An annotation of an entity.

    Attributes:
        property: The annotation property's name, e.g. `rdfs:comment`.
        property_iri: Its IRI.
        value: The value: text, or an IRI.
        language: The text's language tag; null if it has none.
        annotations: The annotation's own annotations, such as its sources, in Manchester syntax.
    """

    property: str
    property_iri: IRI
    value: str
    language: str | None
    annotations: list[str]


class AxiomText(Documented, BaseModel):
    """An axiom.

    Attributes:
        axiom: The axiom in OWL's Manchester syntax, with entities as full IRIs; `entities` gives their names.
        annotations: Its annotations, such as its sources, in Manchester syntax.
    """

    axiom: str
    annotations: list[str]


class SectionAxiom(AxiomText):
    """An axiom about an entity.

    Attributes:
        section: What the axiom says of the entity, e.g. `SubClass Of` or `Types`.
    """

    section: str


class DownloadLink(Documented, BaseModel):
    """A file of the whole ontology, which can be downloaded plain or gzipped.

    Attributes:
        syntax: Its syntax, e.g. `Turtle`.
        url: Where to download it plain.
        size: Its plain size in bytes; null if it's stored gzipped, so that isn't known.
        gzipped_url: Where to download it gzipped, which is usually much smaller.
        gzipped_size: Its gzipped size in bytes; null if it's stored plain, and so gzipped as it's sent.
    """

    syntax: str
    url: str
    size: int | None
    gzipped_url: str
    gzipped_size: int | None


class OntologyResult(Result):
    """The ontology this site serves.

    Attributes:
        title: Its title; null if it has none.
        iri: Its IRI; null if it has none.
        version_iri: The IRI of this version; null if it has none.
        version: Its version, as it states it; null if it doesn't.
        url: Its home page on this site.
        loaded_at: When the site loaded it, in ISO 8601.
        entity_counts: How many entities it declares, by type.
        axiom_counts: How many axioms it has, by kind.
        annotations: Its own annotations, such as its description and license.
        downloads: Files of the whole ontology, open to everyone.
        access_granted: Whether this connection may call the other tools.
        to_get_access: How to get access to the other tools; null if this connection has it.
    """

    title: str | None
    iri: IRI | None
    version_iri: IRI | None
    version: str | None
    url: str
    loaded_at: str
    entity_counts: dict[OWLEntityType, int]
    axiom_counts: dict[AxiomCountKind, int]
    annotations: list[AnnotationText]
    downloads: list[DownloadLink]
    access_granted: bool
    to_get_access: str | None


class Hit(Entity):
    """An entity that a search found.

    Attributes:
        matched_by: What matched: the entity's IRI, its CURIE, or a value.
        value: The text that matched.
        property: The name of the property whose value it is, e.g. `rdfs:label`; null for an IRI or a CURIE.
        exact: Whether the query is the whole of what matched, and not only a part of it.
    """

    matched_by: MatchedBy
    value: str
    property: str | None
    exact: bool


class SearchHits(Paged):
    """A page of the entities that a search found, best first.

    Attributes:
        next_page: The next page's number; null if this is the last, or the last that can be given, as
            `omissions_and_tips` then says.
        total_exact: Whether `total` is exact; if not, there are at least that many.
        results: The entities.
    """

    total_exact: bool
    results: list[Hit]


class EntityDetails(Paged):
    """An entity's details. Its annotations and its axioms share the pages.

    Attributes:
        next_page: The next page's number; null if this is the last, or if it isn't known whether there are more, as
            `omissions_and_tips` then says.
        total: The larger of `annotation_total` and `axiom_total`, or the one that's known; 0 if neither is.
        entity: The entity.
        undeclared: Whether the ontology uses it without declaring it, as some do annotation properties.
        equivalents: Its equivalent classes.
        annotation_total: How many annotations it has; null if they can't be given, as `omissions_and_tips` says.
        annotations: This page of its annotations, such as definitions and synonyms.
        axiom_total: How many axioms it has; null if they can't be given, as `omissions_and_tips` says.
        axioms: This page of the axioms about it, by section.
        entities: The names of the entities that this page's annotations and axioms mention.
    """

    entity: Entity
    undeclared: bool
    equivalents: list[Ref]
    annotation_total: int | None
    annotations: list[AnnotationText]
    axiom_total: int | None
    axioms: list[SectionAxiom]
    entities: list[Ref]


class Node(Ref):
    """An entity in a hierarchy.

    Attributes:
        deprecated: Whether the ontology marks it as deprecated (obsolete).
        children: How many direct children it has.
        descendants: How many entities are below it, at any depth.
        equivalents: The classes that share its place, as they're equivalent to it.
    """

    deprecated: bool
    children: int
    descendants: int
    equivalents: list[Ref]


class Direction(StrEnum):
    """Which way `browse_hierarchy` goes from an entity."""

    CHILDREN = "children"
    PARENTS = "parents"


class HierarchyPage(Paged):
    """A page of a hierarchy's entities: its roots, or an entity's direct children or parents, by name.

    Attributes:
        shown: What the nodes are.
        nodes: The entities.
    """

    shown: Literal["roots", "children", "parents"]
    nodes: list[Node]


class SubjectUsages(Documented, BaseModel):
    """What one entity's axioms and annotations say with the entity asked about.

    Attributes:
        subject: The entity whose axioms they are; null for axioms with no single subject, such as disjointness.
        total: How many of its axioms mention the entity asked about.
        axioms: Those axioms, or the first of them.
    """

    subject: Ref | None
    total: int
    axioms: list[AxiomText]


class UsagesPage(Paged):
    """A page of an entity's usages, by the entity that uses it, or with `subject`, of the usages by that one.

    Attributes:
        total: How many entities use it, axioms with no single subject counting as one; or with `subject`, how many
            usages that one has.
        usage_total: How many usages all the pages have: by every entity, or with `subject`, by that one.
        usages: The usages, by subject.
        entities: The names of the entities that the axioms mention.
    """

    usage_total: int
    usages: list[SubjectUsages]
    entities: list[Ref]


class IndividualItem(Ref):
    """A named individual.

    Attributes:
        deprecated: Whether the ontology marks it as deprecated (obsolete).
        types: The first few classes it's directly an instance of, besides the one asked about.
    """

    deprecated: bool
    types: list[Ref]


class IndividualsPage(Paged):
    """A page of named individuals, by name.

    Attributes:
        individuals: The individuals.
    """

    individuals: list[IndividualItem]


class MentionedAs(Entity):
    """An entity that a mention may refer to.

    Attributes:
        confidence: How well its name fits: `low` for a broad, narrow or related synonym, else `exact`; null if it was
            mentioned by its IRI, CURIE or ID.
    """

    confidence: NameConfidence | None


class FoundMention(Documented, BaseModel):
    """A mention in the text, wherever the same words occur.

    Attributes:
        text: The words, as the text has them.
        offsets: Where they start in the text, in characters from 0.
        matched_by: What they match: a name, a CURIE, an ID or an IRI.
        entities: The entities they may refer to; more than one if the name is ambiguous.
    """

    text: str
    offsets: list[int]
    matched_by: MentionMatchedBy
    entities: list[MentionedAs]


class MentionsFound(Result):
    """The entities that a text mentions, in the order of their first mention.

    Attributes:
        mentions: The mentions.
        next_offset: Where in the text the mentions left out start; null if none were.
    """

    mentions: list[FoundMention]
    next_offset: int | None


@dataclass(frozen=True)
class _Notes:
    """What a result leaves out, collected as it's made.

    Attributes:
        request: The request, for the JSON API's address, which has whole what a tool cuts short.
        lines: The notes, each once, in order.
    """

    request: Request
    lines: dict[str, None] = field(default_factory=dict)

    def add(self, line: str) -> None:
        """Add a note, unless it's there already."""
        self.lines[line] = None

    def _whole(self) -> str:
        return f"The JSON API gives the whole: {route_href(self.request, 'api_swagger_ui')}"

    def cut(self, text: str) -> str:
        """Return a text, cut short with a note if it's too long."""
        if len(text) > MAX_TEXT_CHARS:
            self.add(f"A text longer than {MAX_TEXT_CHARS:,} characters is cut short, ending in “…”. {self._whole()}")
        return cut_text(text, MAX_TEXT_CHARS)

    def annotations(self, annotations: Sequence[AxiomAnnotation]) -> list[str]:
        """Return the annotations of an axiom, or of an annotation, in Manchester syntax."""
        if len(annotations) > MAX_SHOWN_ANNOTATIONS:
            self.add(
                f"An axiom or annotation with more than {MAX_SHOWN_ANNOTATIONS} annotations of its own has only the"
                f" first. {self._whole()}"
            )
        shown = annotations[:MAX_SHOWN_ANNOTATIONS]
        return [self.cut(manchester_text(each.manchester_tokens())) for each in shown]

    def axiom(self, axiom: AnyAxiom) -> AxiomText:
        """Return an axiom in Manchester syntax, with its annotations."""
        return AxiomText(axiom=self.cut(axiom.manchester), annotations=self.annotations(axiom.annotations))

    def equivalents(self, links: Sequence[EntityLink], count: int) -> list[Ref]:
        """Return the first of a class's equivalents, given how many it has."""
        if count > MAX_SHOWN_EQUIVALENTS:
            self.add(
                f"A class with more than {MAX_SHOWN_EQUIVALENTS} equivalent classes has only the first. Its page (url)"
                " has more."
            )
        return [_ref(link) for link in links[:MAX_SHOWN_EQUIVALENTS]]

    def __iter__(self) -> Iterator[str]:
        """Iterate over the notes."""
        return iter(self.lines)


def _request(context: Context) -> Request:
    """Return the HTTP request that a tool answers, whose app is browl's."""
    request = context.request_context.request
    assert isinstance(request, Request)  # the endpoint serves only HTTP
    return request


def _ref(link: EntityLink) -> Ref:
    return Ref(iri=link.iri, name=link.name, url=link.href)


def _refs(iris: Iterable[IRI], entities: Mapping[IRI, EntityRef]) -> list[Ref]:
    """Return the entities with these IRIs, each once; without those known only by their IRIs."""
    known = [(iri, entities[iri]) for iri in dict.fromkeys(iris) if iri in entities]
    return [Ref(iri=iri, name=ref.name, url=ref.href) for iri, ref in known if ref.name != iri or ref.href is not None]


def _next(page: int, page_size: int, total: int) -> int | None:
    return page + 1 if page * page_size < total else None


def _slice[T](items: Sequence[T], page: int, page_size: int) -> Sequence[T]:
    return items[(page - 1) * page_size : page * page_size]


def _missing(what: str, too_many: bool, again: str) -> str:
    """Return the note on an entity's annotations or axioms that a result hasn't.

    Args:
        what: Which they are.
        too_many: Whether there are too many to give. If not, reading them failed, which may not last.
        again: What to do in that case.
    """
    if too_many:
        return f"The {what} aren't given: there are too many."
    return f"The {what} couldn't be read, because of a temporary problem on the site. {again}"


type _Flat = tuple[AnnotationText, list[IRI]]
"""An annotation, and the IRIs it mentions."""


def _flat_annotations(
    panel: AnnotationsPanel, first: int, last: int, notes: _Notes, again: str
) -> tuple[list[_Flat], int | None]:
    """Return an annotations panel's annotations from one number to another, in its order, and how many there are.

    None, with a note, if the panel hasn't them; `again` is as for `_missing`.
    """
    if panel.groups is None:
        notes.add(_missing("annotations", panel.too_many, again))
        return [], None
    if panel.annotations_left_out is not None:
        notes.add("The annotations' own annotations, such as their sources, couldn't be given.")
    pairs = [(group.property, value) for group in panel.groups for value in group.values]
    flat: list[_Flat] = []
    for property_, value in pairs[first:last]:
        mentioned = [iri for each in value.annotations[:MAX_SHOWN_ANNOTATIONS] for iri in each.iris()]
        if isinstance(value, IRIValue):
            text, language = str(value.iri), None
            mentioned.append(value.iri)
        else:
            text, language = value.lexical, value.language
        annotation = AnnotationText(
            property=panel.entities[property_].name if property_ in panel.entities else property_,
            property_iri=property_,
            value=notes.cut(text),
            language=language,
            annotations=notes.annotations(value.annotations),
        )
        flat.append((annotation, mentioned))
    return flat, len(pairs)


async def ontology_info(context: Context) -> OntologyResult:
    """Describe the ontology this site serves: its title, version, size, description, license and downloads.

    Call it first, to learn what the ontology covers and whether this connection may use the other tools. It needs no
    sign-in; the others may. Next, call search to find an entity, or browse_hierarchy to explore from the roots.
    """
    request = _request(context)
    ontology = await read_ontology(request, await request.app.state.jobs.current())
    notes = _Notes(request)
    again = "To get them, call ontology_info again."
    flat, total = _flat_annotations(ontology.annotations, 0, ONTOLOGY_ANNOTATIONS, notes, again)
    if total is not None and total > ONTOLOGY_ANNOTATIONS:
        notes.add(
            f"Only the first {ONTOLOGY_ANNOTATIONS} of the ontology's {total} annotations. Its page has them all."
        )
    meta = ontology.meta
    refusal: str | None = request.state.mcp_refusal
    return OntologyResult(
        title=meta.title,
        iri=meta.ontology_iri,
        version_iri=meta.version_iri,
        version=meta.version_info,
        url=front_href(request),
        loaded_at=meta.loaded_at.isoformat(),
        entity_counts=ontology.entity_counts,
        axiom_counts=ontology.axiom_counts,
        annotations=[text for text, _ in flat],
        downloads=[
            DownloadLink(
                syntax=each.syntax,
                url=each.href,
                size=None if each.gzipped else each.size,
                gzipped_url=each.gzip_href,
                gzipped_size=each.size if each.gzipped else None,
            )
            for each in ontology.downloads
        ],
        access_granted=refusal is None,
        to_get_access=refusal,
        omissions_and_tips=list(notes),
    )


IRIArgument = Annotated[
    IRI,
    Field(description="The entity's full IRI, as other tools give it. To find it by name, CURIE or ID, use search."),
]
PageArgument = Annotated[int, Field(ge=1, le=MAX_PAGE, description="The page to get, from 1.")]


async def search(
    context: Context,
    query: Annotated[str, Field(description="A name, synonym, CURIE, ID or IRI, or part of one, as exact says.")],
    types: Annotated[list[EntityType] | None, Field(description="Find only entities of these types.")] = None,
    exact: Annotated[
        bool,
        Field(
            description="true: find only entities with a name or synonym that is the whole query, or whose IRI or CURIE"
            " it is. false: after those, also find entities with a name or synonym that contains the query as a phrase:"
            " the same words, in the same order, with the same spaces and punctuation. Each must be a whole word, but"
            " the last may be only the start of one, so “aortic val” finds “left aortic valve”, but not “valve of the"
            " aortic root”. false also finds entities whose CURIE, or the ID at its end, starts with the query. Neither"
            " minds case or accents in names."
        ),
    ] = False,
    any_order: Annotated[
        bool,
        Field(
            description="true: find entities with a name or synonym that has all the words of the query, in any order,"
            " so “lung lobe” finds “lobe of lung”. Each must be a complete word, the last one too. Only spaces separate"
            f" words, so “T-cell” is one. It takes at most {MAX_CHUNKS} different words, and can't be used with"
            " exact=true."
        ),
    ] = False,
    deprecated: Annotated[
        bool | None, Field(description="true: only deprecated entities; false: only current ones; null: both.")
    ] = None,
    page: PageArgument = 1,
    page_size: Annotated[int, Field(ge=1, le=50, description="How many results a page has.")] = 10,
) -> SearchHits:
    """Find entities by name, synonym, CURIE, ID or IRI, best match first.

    Use it to turn a word into the IRI that the other tools take. It matches text, not meanings, and words only in the
    order given, unless any_order is true. For the entities in a sentence or a longer text, use find_mentions. Next,
    call get_entity with a result's iri.
    """
    request = _request(context)
    if exact and any_order:
        raise bad("exact and any_order can't both be true. Set one of them to false.")
    match: SearchMatch = "exact" if exact else "any-order" if any_order else "phrase"
    params = SearchParams(q=query, match=match, type=types, deprecated=deprecated, page=page, page_size=page_size)
    found = await read_search(request, await request.app.state.jobs.current(), params)
    notes = _Notes(request)
    if not found.items:
        if not any_order and reorderable(chunks(query)):
            notes.add(
                "Nothing matches the words in this order. Try any_order=true with exact=false, to find names that have"
                " them in any order. Or try a synonym, a shorter query, or no types."
            )
        else:
            notes.add("Nothing matches. Try a synonym, a shorter query, or exact=false and no types.")
    next_page = _next(page, page_size, found.total)
    if next_page is not None and page * page_size > MAX_OFFSET:  # what `read_search` refuses
        next_page = None
        notes.add(
            "There are more results, but no page after this one can be given. To narrow the search, use a longer query,"
            " exact=true or types."
        )
    return SearchHits(
        page=page,
        next_page=next_page,
        total=found.total,
        total_exact=found.total_exact,
        results=[
            Hit(
                iri=each.iri,
                name=each.name,
                url=each.href,
                curie=each.curie,
                types=each.types,
                deprecated=each.deprecated,
                matched_by=each.matched_by,
                value=notes.cut(each.value),
                property=None if each.property is None else each.property.name,
                exact=each.exact,
            )
            for each in found.items
        ],
        omissions_and_tips=list(notes),
    )


def _axioms_page(
    axioms: EntityAxioms, page: int, page_size: int, notes: _Notes, again: str
) -> tuple[list[SectionAxiom], list[IRI], int | None]:
    """Return a page of an entity's axioms, the IRIs they mention, and how many there are.

    None, with a note, if they can't be given; `again` is as for `_missing`.
    """
    if axioms.sections is None:
        notes.add(_missing("axioms", axioms.too_many, again))
        if axioms.too_many:
            notes.add("find_usages gives the axioms of other entities that mention this one.")
        return [], [], None
    if axioms.annotations_left_out is not None:
        notes.add("The axioms' annotations, such as their sources, couldn't be given.")
    listed = [
        (section.label if section.property is None else section.property.name, axiom)
        for section in axioms.sections
        for axiom in section.axioms
    ]
    shown = _slice(listed, page, page_size)
    texts = [SectionAxiom(section=label, **notes.axiom(axiom).model_dump()) for label, axiom in shown]
    return texts, axiom_iris(axiom for _, axiom in shown), len(listed)


def _entity(header: EntityHeader) -> Entity:
    return Entity(
        iri=header.iri,
        name=header.name,
        url=header.href,
        curie=header.curie,
        types=header.types,
        deprecated=header.deprecated,
    )


async def get_entity(
    context: Context,
    iri: IRIArgument,
    page: PageArgument = 1,
    page_size: Annotated[
        int, Field(ge=1, le=100, description="How many annotations, and how many axioms, a page has.")
    ] = 20,
) -> EntityDetails:
    """Get what the ontology says about one entity: its definition, synonyms and other annotations, and its axioms.

    Axioms are in OWL's Manchester syntax. Use it once you have an IRI, e.g. from search. An individual's classes and
    property values are among its axioms. Next, call browse_hierarchy for its parents and children, or find_usages for
    the other entities whose axioms mention it.
    """
    request = _request(context)
    state = await request.app.state.jobs.current()  # one, so that all of it is of one generation
    header = await read_header(request, state, iri)
    async with task_group() as group:
        panel_task = group.create_task(read_entity_annotations(request, state, iri))
        axioms_task = group.create_task(read_entity_axioms(request, state, iri))
    panel, axioms = panel_task.result(), axioms_task.result()
    notes = _Notes(request)
    again = (
        "So this page is incomplete, and there may be more pages. To get the rest, call get_entity again with"
        f" page={page}."
    )
    flat, annotation_total = _flat_annotations(panel, (page - 1) * page_size, page * page_size, notes, again)
    axiom_texts, mentioned, axiom_total = _axioms_page(axioms, page, page_size, notes, again)
    known = [count for count in (annotation_total, axiom_total) if count is not None]
    total = max(known, default=0)
    if len(known) == 2 and page > page_count(total, page_size):  # else the page may be one of those not counted
        raise page_past(page)
    if (next_page := _next(page, page_size, total)) is not None:
        notes.add(f"There are more annotations or axioms: call get_entity again with page={next_page}.")
    in_annotations = [each for text, iris in flat for each in (text.property_iri, *iris)]
    return EntityDetails(
        page=page,
        next_page=next_page,
        total=total,
        entity=_entity(header),
        undeclared=header.undeclared,
        equivalents=notes.equivalents(header.equivalents, len(header.equivalents)),
        annotation_total=annotation_total,
        annotations=[text for text, _ in flat],
        axiom_total=axiom_total,
        axioms=axiom_texts,
        entities=_refs([*in_annotations, *mentioned], {**panel.entities, **axioms.entities}),
        omissions_and_tips=list(notes),
    )


def _node(node: HierarchyNode, notes: _Notes) -> Node:
    return Node(
        iri=node.iri,
        name=node.name,
        url=node.href,
        deprecated=node.deprecated,
        children=node.children,
        descendants=node.descendants,
        equivalents=notes.equivalents(node.equivalents, node.equivalent_count),
    )


async def browse_hierarchy(
    context: Context,
    iri: Annotated[
        IRI | None,
        Field(description="The entity whose children or parents to list. Leave it out to list the hierarchy's roots."),
    ] = None,
    direction: Annotated[
        Direction, Field(description="Which way to go from iri: children (narrower) or parents (broader).")
    ] = Direction.CHILDREN,
    hierarchy: Annotated[
        Hierarchy | None,
        Field(
            description="Which hierarchy. Without iri, the one whose roots to list; classes if left out. With iri,"
            " needed only if it's in several."
        ),
    ] = None,
    page: PageArgument = 1,
    page_size: Annotated[int, Field(ge=1, le=100, description="How many entities a page has.")] = 25,
) -> HierarchyPage:
    """List the roots of a hierarchy, or the direct children or parents of a class or property.

    To explore the ontology without knowing any of its terms, call it without arguments: it gives the root classes. Then
    go down one level at a time, by calling it again with a node's iri. For the root properties, set hierarchy. Use it
    also to find broader and narrower terms. Each node says how many children and descendants it has. For a class's
    instances, use list_individuals. Next, call get_entity for a node's details.
    """
    request = _request(context)
    state = await request.app.state.jobs.current()
    notes = _Notes(request)
    shown: Literal["roots", "children", "parents"]
    if iri is None:
        shown = "roots"
        found = await read_root_page(request, state, hierarchy or Hierarchy.CLASSES, page, page_size)
        nodes, total = found.items, found.total
        if direction is Direction.PARENTS:
            notes.add("Roots have no parents, so direction was ignored. To get an entity's parents, give its iri.")
    elif direction is Direction.CHILDREN:
        shown = "children"
        found = await read_child_page(request, state, iri, hierarchy, page, page_size)
        nodes, total = found.items, found.total
    else:
        shown = "parents"
        parents = await read_parents(request, state, iri, hierarchy)
        total = len(parents.parents)
        if page > page_count(total, page_size):
            raise page_past(page)
        nodes = list(_slice(parents.parents, page, page_size))
        if parents.more:
            notes.add(f"The entity has more than {total} parents; the others aren't counted, and can't be given.")
    return HierarchyPage(
        page=page,
        next_page=_next(page, page_size, total),
        total=total,
        shown=shown,
        nodes=[_node(node, notes) for node in nodes],
        omissions_and_tips=list(notes),
    )


async def find_usages(
    context: Context,
    iri: IRIArgument,
    subject: Annotated[
        IRI | NoSubject | None,
        Field(
            description=f"To get all the usages by one entity, its IRI; or {NO_SUBJECT} for the axioms with no single"
            " subject. Leave it out to list every entity that uses iri."
        ),
    ] = None,
    page: PageArgument = 1,
    page_size: Annotated[
        int, Field(ge=1, le=50, description="How many entities a page has, or with subject, how many usages.")
    ] = 10,
) -> UsagesPage:
    """Find where an entity is used: the axioms and annotations of other entities that mention it.

    Use it for questions such as what is part of the heart, or which classes use a property. Usages are grouped by the
    entity they're about, with a few axioms of each; call it again with that entity as subject for the rest. It doesn't
    follow the hierarchy. Next, call get_entity with a subject's iri.
    """
    request = _request(context)
    state = await request.app.state.jobs.current()
    notes = _Notes(request)
    if subject is None:
        found = await read_usage_page(request, state, iri, page, page_size, SUBJECT_AXIOMS)
        groups = [(each.subject, each.usages, each.axioms) for each in found.items]
        total, usage_total = found.total, found.usages
        left_out, entities = found.annotations_left_out, found.entities
        if any(each.more for each in found.items):
            notes.add(
                f"A subject with more than {SUBJECT_AXIOMS} usages has only the first here. For the rest, call"
                f" find_usages with its iri as subject, or subject={NO_SUBJECT} where the subject is null."
            )
    else:
        one = None if subject == NO_SUBJECT else IRI(subject)
        of_subject = await read_subject_usage_page(request, state, iri, one, page, page_size)
        total = usage_total = of_subject.total
        left_out, entities = of_subject.annotations_left_out, of_subject.entities
        groups = [(of_subject.subject, total, of_subject.items)] if total else []
    if left_out is not None:
        notes.add("The axioms' annotations couldn't be given, so an axiom may not show how it uses the entity.")
    return UsagesPage(
        page=page,
        next_page=_next(page, page_size, total),
        total=total,
        usage_total=usage_total,
        usages=[
            SubjectUsages(
                subject=None if link is None else _ref(link),
                total=count,
                axioms=[notes.axiom(axiom) for axiom in axioms],
            )
            for link, count, axioms in groups
        ],
        entities=_refs(axiom_iris(axiom for _, _, axioms in groups for axiom in axioms), entities),
        omissions_and_tips=list(notes),
    )


async def list_individuals(
    context: Context,
    class_iri: Annotated[
        IRI | None,
        Field(description="List only the direct instances of this class. Leave it out for every named individual."),
    ] = None,
    query: Annotated[
        ListText,
        Field(description="List only those with a word in their name that starts with this. Not with class_iri."),
    ] = None,
    page: PageArgument = 1,
    page_size: Annotated[int, Field(ge=1, le=100, description="How many individuals a page has.")] = 25,
) -> IndividualsPage:
    """List named individuals by name: a class's direct instances, or all those in the ontology.

    Many ontologies have only classes: ontology_info says how many named individuals there are. Instances of a class's
    subclasses aren't included; browse_hierarchy gives the subclasses. Next, call get_entity with an individual's iri.
    """
    request = _request(context)
    state = await request.app.state.jobs.current()
    notes = _Notes(request)
    rows: list[tuple[LinkedEntity, list[EntityLink], int]]
    if class_iri is not None:
        members = await read_members(request, state, class_iri, page, page_size)
        total = members.total
        rows = [(each, each.types, each.more_types) for each in members.items]
        if query is not None:
            notes.add("query was ignored, as it can't be used with class_iri.")
    else:
        params = ListParams(q=query, page=page, page_size=page_size)
        listed = await read_entity_list(request, state, params, [OWLEntityType.NAMED_INDIVIDUAL])
        total = listed.total
        rows = [
            (each, each.class_types, each.more_class_types)
            for each in listed.items
            if isinstance(each, ListedIndividual)  # each is, as the list is of individuals
        ]
    if any(more for _, _, more in rows):
        notes.add("An individual of many classes has only the first here. get_entity gives them all.")
    return IndividualsPage(
        page=page,
        next_page=_next(page, page_size, total),
        total=total,
        individuals=[
            IndividualItem(
                iri=each.iri,
                name=each.name,
                url=each.href,
                deprecated=each.deprecated,
                types=[_ref(link) for link in types],
            )
            for each, types, _ in rows
        ],
        omissions_and_tips=list(notes),
    )


def _mentioned_as(iri: IRI, entity: MentionedEntity, confidence: NameConfidence | None) -> MentionedAs:
    return MentionedAs(
        iri=iri,
        name=entity.name,
        url=entity.href,
        curie=entity.curie,
        types=entity.types,
        deprecated=entity.deprecated,
        confidence=confidence,
    )


def _mentions_found(request: Request, text: str, found: Mentions) -> MentionsFound:
    """Return a text's mentions, the same words together."""
    together: dict[tuple[int, str], list[int]] = {}
    for mention in found.mentions:
        words = text[mention.offset : mention.offset + mention.length]
        together.setdefault((mention.match, words), []).append(mention.offset)
    notes = _Notes(request)
    mentions = []
    for (number, words), offsets in together.items():
        match = found.matches[number]
        # An entity may match by several names: the best counts.
        exact = {name.entity for name in match.names if name.confidence is NameConfidence.EXACT}
        named = {name.entity for name in match.names}
        if match.more_entities:
            notes.add("Some words are the names of more entities than are listed. search finds the others.")
        entities = [
            _mentioned_as(
                iri,
                found.entities[iri],
                (NameConfidence.EXACT if iri in exact else NameConfidence.LOW) if iri in named else None,
            )
            for iri in match.entities
        ]
        mentions.append(
            FoundMention(text=notes.cut(words), offsets=offsets, matched_by=match.matched_by, entities=entities)
        )
    if found.next_offset is not None:
        notes.add(
            f"There are more mentions, from character {found.next_offset} on. Call find_mentions again with the text"
            " from there, or with a higher max_mentions."
        )
    return MentionsFound(mentions=mentions, next_offset=found.next_offset, omissions_and_tips=list(notes))


async def find_mentions(
    context: Context,
    text: Annotated[
        str, Field(description="The text, as it is. A site limits its length, and refuses a longer one, saying so.")
    ],
    types: Annotated[
        list[EntityType] | None,
        Field(
            min_length=1,
            max_length=len(EntityType),  # as `MentionsRequest` has it
            description="Find only entities of these types, e.g. class to leave out relations.",
        ),
    ] = None,
    low_confidence: Annotated[
        bool, Field(description="Whether to also match less exact names, such as broad and related synonyms.")
    ] = False,
    deprecated: Annotated[bool, Field(description="Whether to include deprecated entities.")] = True,
    max_mentions: Annotated[int, Field(ge=1, le=500, description="The most mentions to give.")] = 100,
) -> MentionsFound:
    """Find the ontology's entities that a text mentions, by name, synonym, CURIE, ID or IRI, and where.

    Use it to annotate or link a sentence, a paragraph or a report, rather than calling search for each word. It
    matches whole words, not meanings, so check that each entity fits the text. Next, call get_entity with an entity's
    iri to check its definition.
    """
    chosen: dict[str, Any] = {} if types is None else {"type": types}
    query = MentionsRequest(text=text, low_confidence=low_confidence, deprecated=deprecated, **chosen)
    request = _request(context)
    return await read_mentions(
        request, query, lambda found: _mentions_found(request, query.text, found), most=max_mentions
    )


@dataclass(frozen=True)
class ToolDefinition:
    """A tool, as the endpoint serves it and the page documents it.

    Attributes:
        run: What it runs, whose name, docstring and parameters are the tool's.
        title: Its name for people.
        example: The arguments of an example call, which the page shows.
        open: Whether anyone may call it, without signing in or a token.
    """

    run: Callable[..., Awaitable[Result]]
    title: str
    example: Mapping[str, object]
    open: bool = False

    @property
    def name(self) -> str:
        """Return the tool's name."""
        return self.run.__name__


_HEART = "http://purl.obolibrary.org/obo/UBERON_0000948"
"""The IRI that the examples use: Uberon's heart."""

TOOLS = (
    ToolDefinition(ontology_info, "Describe the ontology", {}, open=True),
    ToolDefinition(search, "Search for entities", {"query": "heart", "types": ["class"]}),
    ToolDefinition(get_entity, "Get an entity's details", {"iri": _HEART}),
    ToolDefinition(
        browse_hierarchy,
        "Browse the hierarchies from their roots or from a specified entity",
        {"hierarchy": "classes"},
    ),
    ToolDefinition(find_usages, "Find an entity's usages", {"iri": _HEART, "page_size": 5}),
    ToolDefinition(list_individuals, "List individuals", {"class_iri": _HEART}),
    ToolDefinition(find_mentions, "Find the entities a text mentions", {"text": "The heart pumps blood to the lungs."}),
)
"""Every tool, in the order in which a client lists them."""
