"""What the JSON API (`browl.api`) and the MCP endpoint (`browl.mcp_tools`) both read, from the functions pages use.

Neither calls the other: each calls these, and gives the answers in its own form. A function that reads one entity takes
the job state, so that a caller can read several things of one generation. What can't be given is a `ReadError`, which
the JSON API serves as it is, and the MCP endpoint explains by its `reason`. No function checks access: the callers do.
"""

import sqlite3
from collections.abc import Collection, Mapping, Sequence
from typing import Annotated, Literal

from fastapi import HTTPException, Query, Request, status
from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, ValidationError

from browl import enums
from browl.api_models import (
    AnnotationsPanel,
    AnyListedEntity,
    AxiomCountKind,
    CommonMatch,
    EntityAxioms,
    EntityHeader,
    EntityType,
    Hierarchy,
    HierarchyNode,
    Individual,
    MatchedBy,
    Ontology,
    OWLEntityType,
    Page,
    Parents,
    PropertyRef,
    SearchPage,
    SearchResult,
    SubjectUsagePage,
    UsageGroup,
    UsagePage,
    annotations_panel,
    api_value,
    axiom_iris,
    axiom_sections,
    entity_list_page,
    entity_refs,
    hierarchy_node,
    left_out,
    linked,
)
from browl.derived import Entity, entities_with_iri, read_meta, ready_generation
from browl.entity_lists import EntityList, list_total, read_list_page
from browl.enums import ReadFailure
from browl.hierarchy import MAX_ANCESTORS, node_ids, read_ancestors_of, read_children, read_node, read_nodes
from browl.home import read_home
from browl.individuals import member_count, read_member_page
from browl.jobs import JobState
from browl.links import EntityLink, entity_name, read_entity_links
from browl.names import name_properties, normalize
from browl.overview import read_annotations_panel, read_axioms_panel, read_equivalents
from browl.pager import PageNotFoundError, page_count
from browl.pages import TREES, TreePage, links_root, read_derived
from browl.rdf import IRI
from browl.requests_in_progress import while_connected
from browl.search import (
    MAX_CHUNKS,
    MAX_COUNT,
    MAX_LIMIT,
    MAX_OFFSET,
    MAX_QUERY_CHARS,
    RETRY_AFTER_S,
    SearchBackend,
    SearchMatch,
    SearchQuery,
    SearchUnavailableError,
    chunks,
    encodable,
)
from browl.search_page import PAGE_SIZE as SEARCH_PAGE
from browl.search_page import PropertyChoice, empty_choices, property_choices, read_ids
from browl.settings import Settings
from browl.usage_tab import POLL_S, UsageTab, read_usage_tab
from browl.usages import OneSubject

MAX_LIST_PAGE = 1_000
"""The largest `page_size` of a page of entities."""

LIST_PAGE = 100
"""The default `page_size` of a page of entities."""

MAX_LIST_QUERY_CHARS = 200
"""The longest `q` of a list of entities. What limits a search's cost is its words (`browl.entity_lists.list_total`)."""

MAX_SEARCH_PROPERTIES = 100
"""The most `property=` values a search takes."""

MAX_PAGE = 1_000_000_000
"""The largest `page` any paged route takes: far past any ontology's last, but small enough to keep offsets in range."""

MAX_NODE_EQUIVALENTS = 100
"""The most other members of its equivalence group a hierarchy node lists; it counts them all."""

_GROUP_NAMES = MAX_NODE_EQUIVALENTS + 1
"""The `group_names` of the hierarchy's reads (`browl.hierarchy.read_nodes`), which count the representative."""

_TREES = {Hierarchy(tree.slug): tree for tree in TREES}
"""Each hierarchy's tree page, by its slug as the API names it."""

PageParam = Annotated[int, Query(ge=1, le=MAX_PAGE, description="The page's number, from 1.")]
DeprecatedParam = Annotated[
    bool | None,
    Field(description="`true`: only deprecated entities; `false`: only those that aren't. Both if left out."),
]


def _list_text(text: str | None) -> str | None:
    """Return a list's `q`, normalized.

    Raises:
        ValueError: It isn't valid Unicode, or nothing is left of it, so it would filter nothing.
    """
    if text is None:
        return None
    normalized = normalize(encodable(text))
    if not normalized:
        raise ValueError("the text is blank; leave it out to list every entity")
    return normalized


ListText = Annotated[
    str | None,
    Field(
        max_length=MAX_LIST_QUERY_CHARS,
        description="List only entities whose name, or a word in it, starts with this text, ignoring case and"
        " accents. They're still in name order, not by how well they match.",
    ),
    AfterValidator(_list_text),
]
"""The text that a list's entities' names have a word starting with; None for every entity."""


class ListParams(BaseModel):
    """The parameters of every entity list. Any other is refused, such as a misspelled filter, not ignored."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    q: ListText = None
    deprecated: DeprecatedParam = None
    page: PageParam = 1
    page_size: Annotated[int, Field(ge=1, le=MAX_LIST_PAGE, description="How many entities a page holds.")] = LIST_PAGE


def _current_match(value: object) -> object:
    """Return a `match=` value by its current name: `all` was `phrase`'s up to 0.4.0."""
    return "phrase" if value == "all" else value


class SearchParams(BaseModel):
    """The parameters of a search. Any other is refused, such as a misspelled filter, not ignored."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    q: str = Field(description="The text to find. To list entities without one, use `entities`.")
    match: Annotated[SearchMatch, BeforeValidator(_current_match)] = Field(
        default="exact",
        description="`exact`: values that are the whole text, ignoring case and accents. `phrase` adds values that"
        " have the text as a phrase, as the web search shows: its last word may be only the start of one, so"
        " `heart mus` finds “heart muscle”. `any-order`: values that have all the text's words, each complete, in any"
        " order; those that have them as a phrase come first. Only spaces separate words here, so `T-cell` is one. At"
        f" most {MAX_CHUNKS} different words. `all` is a deprecated name for `phrase`.",
    )
    type: list[EntityType] | None = Field(
        default=None, description="The entity types to find, e.g. `class` or `object-property`; all if none."
    )
    property: Annotated[
        list[IRI] | None,
        Field(
            description="The properties to search, by IRI, from those that `search/properties` lists. If none is given,"
            " those it marks `by_default` are searched.",
            max_length=MAX_SEARCH_PROPERTIES,
        ),
    ] = None
    values: Literal["all", "direct"] = Field(
        default="all", description="`direct`: without values entailed by sub-properties."
    )
    deprecated: DeprecatedParam = None
    page: PageParam = 1
    page_size: Annotated[int, Field(ge=1, le=MAX_LIMIT, description="How many results a page holds.")] = SEARCH_PAGE


class ReadError(HTTPException):
    """What was asked for can't be given: the JSON API's answer, and for other callers, why.

    Attributes:
        reason: Why, for a caller that explains it in its own words.
    """

    def __init__(
        self,
        status_code: int,
        detail: str,
        reason: ReadFailure = ReadFailure.OTHER,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        """Make the JSON API's answer, with the reason."""
        super().__init__(status_code, detail, headers)
        self.reason = reason


def _not_found(iri: str) -> ReadError:
    return ReadError(status.HTTP_404_NOT_FOUND, f"No entity has the IRI {iri!r}.", ReadFailure.UNKNOWN_IRI)


def bad(detail: str, reason: ReadFailure = ReadFailure.OTHER) -> ReadError:
    """Return the error of a request that asks for something that doesn't apply, such as a wrong hierarchy."""
    return ReadError(status.HTTP_400_BAD_REQUEST, detail, reason)


def unreadable(what: str) -> ReadError:
    """Return the error of something that's there, but couldn't be read."""
    return ReadError(status.HTTP_500_INTERNAL_SERVER_ERROR, f"The {what} couldn't be read just now.")


def page_past(page: int) -> ReadError:
    """Return the error of a page past the last."""
    return ReadError(status.HTTP_404_NOT_FOUND, f"Page {page} is past the last.", ReadFailure.PAST_LAST_PAGE)


async def known_entities(request: Request, state: JobState, iri: str) -> list[Entity]:
    """Return an IRI's entities, one per type.

    Raises:
        ReadError: 404, there are none.
    """
    entities = await read_derived(request, lambda connection: entities_with_iri(connection, iri), state)
    if not entities:
        raise _not_found(iri)
    return entities


def _trees_of(entities: Sequence[Entity]) -> list[TreePage]:
    types = {entity.type for entity in entities}
    return [tree for tree in TREES if tree.hierarchy in types]


def _slugs(trees: Sequence[TreePage]) -> str:
    return ", ".join(tree.slug for tree in trees)


def choose_hierarchy(entities: Sequence[Entity], hierarchy: Hierarchy | None) -> TreePage:
    """Return the hierarchy a request asks for, given its IRI's entities, else the one its type is in.

    Raises:
        ReadError: 400, the IRI isn't in the hierarchy asked for; or none is asked for, and the IRI is in none, or
            in several (punning).
    """
    trees = _trees_of(entities)
    if hierarchy is None:
        if len(trees) == 1:
            return trees[0]
        if not trees:
            raise bad(
                "The entity is in no hierarchy. An individual's types are at individual/types.",
                ReadFailure.NO_HIERARCHY,
            )
        raise bad(f"The entity is in several hierarchies; choose one with hierarchy=: {_slugs(trees)}.")
    tree = _TREES[hierarchy]
    if tree not in trees:
        raise bad(f"The entity isn't in the {hierarchy} hierarchy; it's in: {_slugs(trees) or 'none'}.")
    return tree


async def read_ontology(request: Request, state: JobState) -> Ontology:
    """Return the served ontology's metadata, counts, prefixes, imports and annotations, as its home page shows them.

    Its counts also count the declared datatypes, which the home page doesn't.
    """
    datatypes = EntityList(frozenset([enums.EntityKind.DATATYPE]))
    meta, datatype_count = await read_derived(
        request, lambda connection: (read_meta(connection), list_total(connection, datatypes)), state
    )
    home = await read_home(request, state, meta)
    entity_counts = {api_value(OWLEntityType, kind): count for kind, count in home.entity_counts.items()}
    if datatype_count:
        entity_counts[OWLEntityType.DATATYPE] = datatype_count
    return Ontology(
        meta=home.meta,
        entity_counts=entity_counts,
        axiom_counts={api_value(AxiomCountKind, kind): count for kind, count in home.axiom_counts.items()},
        prefixes=home.prefixes,
        prefix_count=home.prefix_count,
        triples=home.triples,
        imports=None if home.imports is None else list(home.imports),
        annotations=annotations_panel(home.annotations, home.links),
        downloads=list(home.downloads),
    )


async def read_header(request: Request, state: JobState, iri: IRI) -> EntityHeader:
    """Return an entity's page header: IRI, CURIE, name, types and equivalent entities."""
    entities = await known_entities(request, state, iri)
    prefix, root = links_root(request)

    def read(connection: sqlite3.Connection) -> EntityHeader:
        equivalents, more = read_equivalents(connection, iri)
        links = read_entity_links(connection, [iri, *equivalents], prefix, root)
        first = entities[0]
        return EntityHeader(
            iri=iri,
            curie=first.curie,
            name=entity_name(first),
            href=links[iri].href,
            deprecated=first.deprecated,
            types=[api_value(EntityType, entity.type) for entity in entities],
            undeclared=any(entity.undeclared for entity in entities),
            equivalents=linked(sorted(equivalents, key=lambda each: links[each].name.casefold()), links),
            more_equivalents=more,
        )

    return await read_derived(request, read, state)


async def read_entity_annotations(request: Request, state: JobState, iri: IRI) -> AnnotationsPanel:
    """Return an entity's annotations panel: its annotations by property, with their axiom annotations."""
    await known_entities(request, state, iri)
    return annotations_panel(*await read_annotations_panel(request, state, iri))


async def read_entity_axioms(request: Request, state: JobState, iri: IRI) -> EntityAxioms:
    """Return an entity's logical-axioms panel, by section (SubClass Of, Equivalent To, …), each axiom whole.

    An individual's property assertions are in its sections, by property.
    """
    entities = await known_entities(request, state, iri)
    individual = any(entity.type == enums.EntityType.NAMED_INDIVIDUAL for entity in entities)
    panel, links = await read_axioms_panel(request, state, iri, individual=individual)
    sections, refs = (None, {}) if panel.groups is None else axiom_sections(panel.groups, links)
    return EntityAxioms(
        iri=iri,
        sections=sections,
        too_many=panel.too_many,
        more_equivalents=panel.more_equivalents,
        annotations_left_out=left_out(panel.annotations_left_out),
        entities=refs,
    )


async def read_parents(request: Request, state: JobState, iri: IRI, hierarchy: Hierarchy | None) -> Parents:
    """Return an entity's direct parents in a hierarchy, with their child and descendant counts, unpaged.

    At most `MAX_ANCESTORS`; `more` says if there are others.
    """
    tree = choose_hierarchy(await known_entities(request, state, iri), hierarchy)
    prefix, root = links_root(request)

    def read(connection: sqlite3.Connection) -> Parents | None:
        node = node_ids(connection, tree.hierarchy, [iri]).get(iri)
        if node is None:
            return None
        # The node, then its parents, first in the walk: one more than the cap tells whether there are more.
        parents = read_ancestors_of(connection, tree.hierarchy, [node], MAX_ANCESTORS + 2).get(node, [])
        nodes = read_nodes(connection, tree.hierarchy, parents[:MAX_ANCESTORS], prefix, root, _GROUP_NAMES)
        return Parents(
            iri=iri,
            hierarchy=Hierarchy(tree.slug),
            parents=[hierarchy_node(each) for each in nodes],
            more=len(parents) > MAX_ANCESTORS,
        )

    found = await read_derived(request, read, state)
    if found is None:
        raise bad(f"The entity isn't in the {tree.slug} hierarchy.")
    return found


def _child_page(page: int, page_size: int, total: int, nodes: list[HierarchyNode]) -> Page[HierarchyNode]:
    if page > page_count(total, page_size):
        raise page_past(page)
    return Page[HierarchyNode](page=page, page_size=page_size, total=total, items=nodes)


async def read_child_page(
    request: Request, state: JobState, iri: IRI, hierarchy: Hierarchy | None, page: int, page_size: int
) -> Page[HierarchyNode]:
    """Return a page of an entity's direct children in a hierarchy, by name, with their counts."""
    tree = choose_hierarchy(await known_entities(request, state, iri), hierarchy)
    prefix, root = links_root(request)

    def read(connection: sqlite3.Connection) -> tuple[int, list[HierarchyNode]] | None:
        node_id = node_ids(connection, tree.hierarchy, [iri]).get(iri)
        node = None if node_id is None else read_node(connection, tree.hierarchy, node_id, prefix, root)
        if node is None:
            return None
        offset = (page - 1) * page_size
        children = read_children(connection, tree.hierarchy, node, prefix, root, offset, page_size, _GROUP_NAMES)
        return children.total, [hierarchy_node(each) for each in children.nodes]

    found = await read_derived(request, read, state)
    if found is None:
        raise bad(f"The entity isn't in the {tree.slug} hierarchy.")
    return _child_page(page, page_size, *found)


async def read_root_page(
    request: Request, state: JobState, hierarchy: Hierarchy, page: int, page_size: int
) -> Page[HierarchyNode]:
    """Return a page of a hierarchy's roots, by name, with their counts."""
    tree = _TREES[hierarchy]
    prefix, root = links_root(request)

    def read(connection: sqlite3.Connection) -> tuple[int, list[HierarchyNode]]:
        offset = (page - 1) * page_size
        roots = read_children(connection, tree.hierarchy, None, prefix, root, offset, page_size, _GROUP_NAMES)
        return roots.total, [hierarchy_node(each) for each in roots.nodes]

    return _child_page(page, page_size, *await read_derived(request, read, state))


async def _usage_tab(
    request: Request,
    state: JobState,
    iri: IRI,
    page: int,
    page_size: int,
    per_subject: int | None = None,
    only: OneSubject | None = None,
) -> UsageTab:
    """Return a page of an entity's usages (`browl.usage_tab.read_usage_tab`), whose `groups` and `count` aren't None.

    Raises:
        ReadError: 404, no entity has the IRI, or the page is past the last; 503, the usages wait for the usage
            table; 500, they can't be given.
    """
    await known_entities(request, state, iri)
    try:
        usage = await read_usage_tab(request, state, iri, page, page_size, per_subject, only)
    except PageNotFoundError as error:
        raise page_past(page) from error
    if usage.preparing:
        raise ReadError(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "The entity's usages are being prepared. Try again shortly.",
            headers={"Retry-After": str(POLL_S)},
        )
    if usage.too_many:
        raise ReadError(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "The page's usages are too large to give.",
            ReadFailure.USAGES_TOO_LARGE,
        )
    if usage.table_failed:
        raise ReadError(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "The entity has too many usages to list without the usage table, which isn't available.",
        )
    if usage.groups is None or usage.count is None:
        raise unreadable("usages")
    return usage


def _subject_link(subject: IRI | None, links: Mapping[IRI, EntityLink]) -> EntityLink | None:
    return None if subject is None else linked([subject], links)[0]


async def read_usage_page(
    request: Request, state: JobState, iri: IRI, page: int, page_size: int, per_subject: int
) -> UsagePage:
    """Return a page of an entity's usages by subject, those with no single subject as one.

    Args:
        request: The request.
        state: The job state whose ready generation to read.
        iri: The entity's IRI.
        page: The page's number, from 1.
        page_size: How many subjects a page holds, by name.
        per_subject: The most axioms given for each; its `more` says if it has others.

    Raises:
        ReadError: As for `_usage_tab`.
    """
    usage = await _usage_tab(request, state, iri, page, page_size, per_subject=per_subject)
    assert usage.groups is not None and usage.count is not None and usage.subjects is not None  # read by subject
    links = usage.links
    groups = []
    for group in usage.groups:
        assert group.usages is not None  # each has it, read by subject
        groups.append(
            UsageGroup(
                subject=_subject_link(group.subject, links),
                usages=group.usages,
                more=group.usages > per_subject,
                axioms=list(group.axioms),
            )
        )
    return UsagePage(
        page=page,
        page_size=page_size,
        total=usage.subjects,
        items=groups,
        usages=usage.count,
        annotations_left_out=left_out(usage.annotations_left_out),
        entities=entity_refs(axiom_iris(axiom for group in groups for axiom in group.axioms), links),
    )


async def read_subject_usage_page(
    request: Request, state: JobState, iri: IRI, subject: IRI | None, page: int, page_size: int
) -> SubjectUsagePage:
    """Return a page of one subject's usages of an entity, or without `subject`, of those with no single subject.

    Raises:
        ReadError: As for `_usage_tab`.
    """
    only = OneSubject(subject)
    usage = await _usage_tab(request, state, iri, page, page_size, only=only)
    assert usage.groups is not None and usage.listed is not None  # read by usage
    axioms = [axiom for group in usage.groups for axiom in group.axioms]
    return SubjectUsagePage(
        page=page,
        page_size=page_size,
        total=usage.listed,
        items=axioms,
        subject=_subject_link(subject, usage.links),
        annotations_left_out=left_out(usage.annotations_left_out),
        entities=entity_refs(axiom_iris(axioms), usage.links),
    )


async def read_members(request: Request, state: JobState, iri: IRI, page: int, page_size: int) -> Page[Individual]:
    """Return a page of a class's named individuals, by name, each with some other types."""
    entities = await known_entities(request, state, iri)
    class_ = next((each for each in entities if each.type == enums.EntityType.CLASS), None)
    if class_ is None:
        raise bad("The entity isn't a class.", ReadFailure.NOT_A_CLASS)
    prefix, root = links_root(request)

    def read(connection: sqlite3.Connection) -> Page[Individual]:
        count = member_count(connection, class_.id)
        members = read_member_page(connection, class_.id, page, prefix, root, count, page_size)
        links = members.links
        items = [
            Individual(
                iri=member.iri,
                name=links[member.iri].name,
                href=links[member.iri].href,
                deprecated=links[member.iri].deprecated,
                types=linked(member.types, links),
                more_types=member.more_types,
            )
            for member in members.members
        ]
        return Page[Individual](page=page, page_size=page_size, total=count, items=items)

    try:
        return await read_derived(request, read, state)
    except PageNotFoundError as error:
        raise page_past(page) from error


async def read_entity_list(
    request: Request, state: JobState, params: ListParams, types: Collection[OWLEntityType]
) -> Page[AnyListedEntity]:
    """Return a page of the entities of these types: what every list route does.

    Raises:
        ReadError: 404, the page is past the last.
    """
    listed = EntityList(frozenset(enums.EntityKind[each.name] for each in types), params.q, params.deprecated)
    prefix, root = links_root(request)
    try:
        found = await read_derived(
            request,
            lambda connection: read_list_page(connection, listed, params.page, params.page_size, prefix, root),
            state,
        )
    except PageNotFoundError as error:
        raise page_past(params.page) from error
    return entity_list_page(found, params.page, params.page_size)


async def read_searchable(
    request: Request, state: JobState, names: Mapping[str, str], include_empty: bool
) -> list[PropertyChoice]:
    """Return the properties `search` finds values of, as the web search offers them, and then the empty ones if asked.

    `search` accepts them all.
    """
    backend: SearchBackend = request.app.state.search
    known = await backend.properties(ready_generation(state), list(names))
    choices = property_choices(known, names, ())
    if include_empty:
        choices += await read_derived(request, lambda connection: empty_choices(connection, known, names), state)
    return choices


async def read_search(request: Request, state: JobState, params: SearchParams) -> SearchPage:
    """Return a page of search results, best first, each with the value and property it matched through.

    Raises:
        ReadError: 400, the parameters aren't valid together; 404, the page is past the last; 503, the search can't be
            answered now.
        ClientDisconnect: The client has gone.
    """
    offset = (params.page - 1) * params.page_size
    if offset > MAX_OFFSET:
        raise bad(f"Search can't page past its first {MAX_OFFSET} results.")
    settings: Settings = request.app.state.settings
    names = name_properties(settings)
    chosen = frozenset(params.property or ())
    splits = params.match == "any-order" and len(params.q) <= MAX_QUERY_CHARS  # a longer one is refused below
    if splits and len(chunks(params.q)) > MAX_CHUNKS:
        raise bad(f"A search in any order takes at most {MAX_CHUNKS} different words.")
    try:
        query = SearchQuery(
            params.q,
            types=frozenset(api_value(enums.EntityType, each) for each in params.type or ()) or None,
            properties=chosen or None,
            order=tuple(names),
            entailed=params.values == "all",
            deprecated=params.deprecated,
            match=params.match,
            limit=params.page_size,
            offset=offset,
            count_to=MAX_COUNT,
        )
    except ValidationError as error:
        raise bad("The query isn't valid: too long, or not valid Unicode.") from error
    generation = ready_generation(state)
    backend: SearchBackend = request.app.state.search
    labels = {each.iri: each.label for each in await read_searchable(request, state, names, include_empty=bool(chosen))}
    if unknown := sorted(chosen - set(labels)):
        raise bad(f"Search has no such property: {', '.join(unknown)}.")
    try:
        results = await while_connected(request, backend.search(generation, query))
    except SearchUnavailableError as error:
        headers = {"Retry-After": str(RETRY_AFTER_S)}
        raise ReadError(status.HTTP_503_SERVICE_UNAVAILABLE, str(error), headers=headers) from error
    count = 0 if results.count is None or not normalize(params.q) else results.count
    exact = count < MAX_COUNT
    if exact and params.page > page_count(count, params.page_size):
        raise page_past(params.page)
    prefix, root = links_root(request)
    iris = [hit.iri for hit in results.hits]
    links, ids = await read_derived(
        request,
        lambda connection: (read_entity_links(connection, iris, prefix, root), read_ids(connection, iris)),
        state,
    )

    def ref(iri: IRI) -> PropertyRef:
        return PropertyRef(iri=iri, name=labels.get(iri, iri))

    items = [
        SearchResult(
            iri=hit.iri,
            name=links[hit.iri].name,
            href=links[hit.iri].href,
            deprecated=links[hit.iri].deprecated,
            curie=ids[hit.iri].curie,
            types=[api_value(EntityType, each) for each in hit.types],
            undeclared=ids[hit.iri].undeclared,
            value=hit.value,
            language=hit.language,
            property=None if hit.property is None else ref(hit.property),
            matched_by=api_value(MatchedBy, hit.by),
            exact=hit.exact,
        )
        for hit in results.hits
    ]
    common = [
        CommonMatch(
            value=found.value,
            property=ref(found.property),
            type_counts={api_value(EntityType, kind): count for kind, count, _ in found.counts},
            exact=found.exact,
        )
        for found in results.common
    ]
    return SearchPage(
        page=params.page, page_size=params.page_size, total=count, total_exact=exact, items=items, common=common
    )
