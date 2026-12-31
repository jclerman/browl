"""The JSON API's response models (DESIGN.md §2.13, JSON API), and their conversion from the pages' data.

The pages' own models (`browl.overview`, `browl.hierarchy`, `browl.usage_tab`, `browl.individuals`, `browl.search`)
hold what each panel shows; these give the same data in a stable shape. An axiom, and an axiom annotation, is
`browl.owl`'s own node, served as `browl.owl.AnyAxiom` (or `browl.owl.Annotation`): its structure, discriminated by
`type`, with its whole Manchester syntax (`manchester`), so the OpenAPI schema documents every kind. A response that
holds axioms names the IRIs they mention once, in its `entities` map.

The API's own fields spell every enumerated value they give or take in lower case, its words joined by dashes, as in
`object-property` or `sub-class-of`, whatever the pages' own enums store: `EntityType`, `OWLEntityType`, `Section`,
`LeftOut` and `AxiomCountKind` are the API's, each member named as its source's (`api_value`). Inside an axiom or an
annotation, a `browl.owl` node, values keep OWL's spelling: `"type": "SubClassOf"`, `"kind": "Class"`.
"""

from collections.abc import Iterable, Mapping
from enum import StrEnum
from typing import Annotated, Any, Literal, Self

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    NonNegativeInt,
    PositiveInt,
    TypeAdapter,
    model_validator,
)

import browl.annotations
import browl.axioms
import browl.derived
import browl.entity_lists
import browl.enums
import browl.frames
import browl.overview
from browl import owl
from browl.documented import Described, Documented
from browl.download import Download
from browl.emails import parse_email
from browl.enums import TokenType
from browl.frames import AxiomGroup
from browl.hierarchy import TreeNode
from browl.jobtypes import ImportResult
from browl.language_tags import LANGUAGE_TAG_EXAMPLES, is_language_tag
from browl.links import EntityLink, no_link
from browl.overview import shown_name
from browl.rdf import IRI, Curie, LanguageTag, PrefixName
from browl.search import encodable
from browl.settings import MENTIONED_TYPES
from browl.token_labels import MAX_LABEL_CHARS, parse_label

API_TITLE = "browl JSON API"
"""The title of the API's OpenAPI schema and docs page."""

NAMED_UNIONS: dict[str, Any] = {
    "AnyAxiom": owl.AnyAxiom,
    "ClassExpression": owl.ClassExpression,
    "DataRange": owl.DataRange,
}
"""The unions of `browl.owl`'s nodes that the OpenAPI schema names as schemas of their own (`named_unions`)."""

BAD_PARAMETER = {
    "description": "Bad parameter: the first validation errors, as a list, or the route's own message",
    "content": {
        "application/json": {
            "schema": {
                "anyOf": [
                    {"$ref": "#/components/schemas/HTTPValidationError"},
                    {
                        "type": "object",
                        "properties": {"detail": {"type": "string"}},
                        "required": ["detail"],
                    },
                ]
            }
        }
    },
}
"""The API's answer to a bad parameter, 400 (`browl.api.validation_error`), as its schema gives it."""

MAX_BAD_PARAMETERS = 20
"""The most errors that answer lists: a body can have hundreds of thousands, such as unknown fields."""

MAX_MENTION_PROPERTIES = 100
"""The most properties a request for a text's mentions can list."""

BAD_PARAMETER_FIELDS = ("type", "loc", "msg")
"""What that answer gives of each of FastAPI's validation errors.

Not `input`, what the request gave, nor `ctx`, which may hold it: JSON can't always carry them back, e.g. a lone
surrogate or `NaN`.
"""


def _email(text: str) -> str:
    try:
        return parse_email(text)
    except ValueError as error:
        # In a query string an unescaped "+" is a space, which no address has, so it can't name another user.
        raise ValueError("not an email address; in a URL, write its + as %2B") from error


def _label(text: str) -> str:
    try:
        return parse_label(text)
    except ValueError as error:
        raise ValueError(f"a label has 1 to {MAX_LABEL_CHARS} characters, none of them control characters") from error


def _language(tag: str) -> str:
    if not is_language_tag(tag):
        raise ValueError("not a language tag browl accepts, such as en, en-US or zh-Hant")
    return tag.lower()


EmailAddress = Annotated[str, AfterValidator(_email)]
"""An email address a request gives, trimmed and lowercased (`browl.emails.parse_email`)."""

TokenLabel = Annotated[str, AfterValidator(_label)]
"""A token's label a request gives, trimmed (`browl.token_labels.parse_label`)."""


def api_value[E: StrEnum](enum: type[E], value: StrEnum) -> E:
    """Return the member of an API enum named as a source enum's member is, e.g. `EntityType.OBJECT_PROPERTY`.

    It works the other way round too, for a value that a request gives.
    """
    return enum[value.name]


class EntityType(Documented, StrEnum):
    """An entity's type. An IRI can have several."""

    # As the API spells `browl.enums.EntityType`. `OWLEntityType` has the same words for OWL's own entity types, with
    # `datatype` and without `ontology`.

    ONTOLOGY = "ontology"
    CLASS = "class"
    OBJECT_PROPERTY = "object-property"
    DATA_PROPERTY = "data-property"
    ANNOTATION_PROPERTY = "annotation-property"
    NAMED_INDIVIDUAL = "named-individual"


class MatchedBy(Documented, StrEnum):
    """What a search result matched by (`browl.enums.SearchMatchedBy`).

    Attributes:
        VALUE: An annotation value.
        CURIE: The entity's CURIE, as the query gives it or as its page shows it.
        IRI: The entity's IRI.
    """

    VALUE = "value"
    CURIE = "curie"
    IRI = "iri"


class MentionMatchedBy(Documented, StrEnum):
    """How a text mentions an entity (`browl.enums.MentionMatchedBy`).

    Attributes:
        NAME: By a name, such as a label or synonym.
        CURIE: By the entity's CURIE, exactly.
        ID: By another ID of its own: the end of its IRI, or a value of an ID property; or by any of its IDs written
            otherwise, such as in another case.
        IRI: By the entity's IRI, exactly.
    """

    NAME = "name"
    CURIE = "curie"
    ID = "id"
    IRI = "iri"


class NameConfidence(Documented, StrEnum):
    """How far a name found in a text can be taken to mean its entity (`browl.enums.NameConfidence`).

    Attributes:
        EXACT: Its property gives names of the entity itself.
        LOW: This site rates its property as one whose values often name something else, such as broad synonyms.
    """

    EXACT = "exact"
    LOW = "low"


class TextUnits(Documented, StrEnum):
    """What a mention's `offset` and `length` count.

    Attributes:
        CODE_POINTS: Unicode code points, as Python's strings do.
        UTF_16: UTF-16 code units, as JavaScript's and Java's strings do.
    """

    CODE_POINTS = "code-points"
    UTF_16 = "utf-16"


class OWLEntityType(Documented, StrEnum):
    """One of OWL 2's own types of entity, which include datatypes, but not the ontology itself."""

    # As the API spells `browl.enums.EntityKind`: a listed entity's type, or an axiom section's. Not the kinds of an
    # axiom's entities (`EntityKind` in the schema), which OWL 2 spells, as in `ObjectProperty`.

    CLASS = "class"
    DATATYPE = "datatype"
    OBJECT_PROPERTY = "object-property"
    DATA_PROPERTY = "data-property"
    ANNOTATION_PROPERTY = "annotation-property"
    NAMED_INDIVIDUAL = "named-individual"


class Hierarchy(Documented, StrEnum):
    """A hierarchy, by its tree page's slug (`browl.pages.TREES`): of classes, or of a kind of property."""

    CLASSES = "classes"
    OBJECT_PROPERTIES = "object-properties"
    DATA_PROPERTIES = "data-properties"
    ANNOTATION_PROPERTIES = "annotation-properties"


class Section(Documented, StrEnum):
    """A section of an entity's frame (`browl.frames.Section`), as the API spells it."""

    SUB_CLASS_OF = "sub-class-of"
    EQUIVALENT_TO = "equivalent-to"
    DISJOINT_WITH = "disjoint-with"
    DISJOINT_UNION_OF = "disjoint-union-of"
    KEYS = "keys"
    GENERAL = "general"
    DOMAINS = "domains"
    RANGES = "ranges"
    CHARACTERISTICS = "characteristics"
    SUB_PROPERTY_OF = "sub-property-of"
    INVERSE_OF = "inverse-of"
    CHAINS = "chains"
    TYPES = "types"
    SAME_AS = "same-as"
    DIFFERENT_FROM = "different-from"
    OBJECT_ASSERTIONS = "object-assertions"
    DATA_ASSERTIONS = "data-assertions"
    NEGATIVE_ASSERTIONS = "negative-assertions"
    OTHER = "other"


class LeftOut(Documented, StrEnum):
    """Why a panel's axiom annotations are left out: too many to show, or unreadable."""

    TOO_MANY = "too-many"
    FAILED = "failed"


class AxiomCountKind(Documented, StrEnum):
    """A kind of axiom the ontology's counts count (`browl.enums.AxiomCountKind`), as the API spells it."""

    LOGICAL = "logical"
    DECLARATION = "declaration"
    ANNOTATION = "annotation"
    DATATYPE_DEFINITION = "datatype-definition"


def left_out(value: browl.enums.AnnotationsLeftOut | None) -> LeftOut | None:
    """Return why a panel's axiom annotations are left out as the API spells it; None if they aren't."""
    return None if value is None else api_value(LeftOut, value)


class Info(Documented, BaseModel):
    """browl's own name and version.

    Attributes:
        name: Always "browl".
        version: Its version (`browl.__version__`): a release's, or between releases a development version after it.
    """

    model_config = ConfigDict(frozen=True)

    name: Literal["browl"]
    version: str


class NewUser(Documented, BaseModel):
    """A user to add. They aren't an admin: only the site's Users page makes one.

    Attributes:
        email: The email address of their Google account.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    email: EmailAddress


class User(Documented, BaseModel):
    """A user who isn't an admin.

    Attributes:
        email: Their email address, as it was added, in lower case.
        added_at: When they were added.
    """

    model_config = ConfigDict(frozen=True)

    email: str
    added_at: AwareDatetime


class NewToken(Documented, BaseModel):
    """A token to create for a user, which is always read-only.

    Attributes:
        email: The user's email address.
        label: Its name, which none of the user's other tokens may have.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    email: EmailAddress
    label: TokenLabel


class UserToken(Documented, BaseModel):
    """A user's API token, without the token itself, which only the response that creates it has.

    Attributes:
        id: Its number, by which it's revoked. No other token ever has it.
        label: Its name, unique among the user's.
        type: What it may be used for; a user's is always `read-only`.
        issuer: The email address of who created it: the user, or an admin. In lower case, and a Gmail address without
            dots before the `@`.
        created_at: When it was created.
        last_used_at: When a request last used it, to within a minute; null if none has.
    """

    model_config = ConfigDict(frozen=True, from_attributes=True)

    id: PositiveInt
    label: str
    type: Annotated[TokenType, Described(TokenType)]
    issuer: str
    created_at: AwareDatetime
    last_used_at: AwareDatetime | None


class CreatedToken(UserToken):
    """A user's new API token, with the token itself, which isn't given again.

    Attributes:
        token: The token, to send as `Authorization: Bearer` and it.
    """

    token: str


class ErrorMessage(Documented, BaseModel):
    """Why a request was refused.

    Attributes:
        detail: The reason.
    """

    model_config = ConfigDict(frozen=True)

    detail: str


class FunctionCacheStats(Documented, BaseModel):
    """A cached function (`browl.caches.lru_cache`), with its cache's statistics since the app started or was cleared.

    Attributes:
        kind: Always `function`.
        name: The cached function's module and name, such as "browl.static._digest".
        hits: How many calls found a result.
        misses: How many didn't.
        maxsize: The most results it keeps; null if it has no limit.
        size: How many results it has.
    """

    model_config = ConfigDict(frozen=True)

    kind: Literal["function"] = "function"
    name: str
    hits: NonNegativeInt
    misses: NonNegativeInt
    maxsize: NonNegativeInt | None
    size: NonNegativeInt


class PageCacheStats(Documented, BaseModel):
    """The page cache (DESIGN.md §2.10), with its statistics since the app started or it was last cleared.

    Attributes:
        kind: Always `page`.
        name: Always "page".
        hits: How many lookups found a page.
        misses: How many didn't.
        maxsize: The most pages it keeps; 0 if it's off.
        size: How many pages it has.
        bytes: How many bytes its pages take: their bodies and headers.
        maxbytes: The most bytes its pages take in all; null if it has no byte limit.
        maxentrybytes: The most bytes one page takes; a larger page isn't kept.
        rejected: How many times a page wasn't kept as larger than `maxentrybytes`; each request for one counts.
        largest: How many bytes its largest page takes; null if it's empty.
    """

    model_config = ConfigDict(frozen=True)

    kind: Literal["page"] = "page"
    name: Literal["page"]
    hits: NonNegativeInt
    misses: NonNegativeInt
    maxsize: NonNegativeInt
    size: NonNegativeInt
    bytes: NonNegativeInt
    maxbytes: NonNegativeInt | None
    maxentrybytes: NonNegativeInt
    rejected: NonNegativeInt
    largest: NonNegativeInt | None


type CacheStats = Annotated[FunctionCacheStats | PageCacheStats, Field(discriminator="kind")]
"""One of the app's in-process caches, with its kind's statistics: a field a kind lacks is left out, not null."""


class Page[T](Documented, BaseModel):
    """One page of a paged route's items.

    Attributes:
        page: The page's number, starting at 1.
        page_size: The most items a page holds. Every page has this many items except the last, which may have
            fewer.
        total: The number of items across all pages. If `total_exact` is false, the true number may be higher.
        total_exact: Whether `total` is the true number of items. It's false only when counting stopped early, as
            search's does for very many results.
        items: The items on this page.
    """

    model_config = ConfigDict(frozen=True)

    page: PositiveInt
    page_size: PositiveInt
    total: NonNegativeInt
    total_exact: bool = True
    items: list[T]


class EntityRef(Documented, BaseModel):
    """How the API names an IRI that an object mentions, and where its page is: a value of an `entities` map.

    Attributes:
        name: The name the pages show for it: an entity's display name, else its IRI; for an IRI with no page here, in
            a standard vocabulary, its prefixed name (`rdfs:label`), else the IRI.
        href: Its page's root-relative link; None if it has no page here.
        deprecated: Whether it's a deprecated entity: its IRI is annotated `owl:deprecated` true.
    """

    model_config = ConfigDict(frozen=True)

    name: str
    href: str | None
    deprecated: bool = False


def _keyed_by_pattern(schema: dict[str, Any]) -> None:
    """Describe a map whose keys have a pattern, e.g. prefix names, by it (`propertyNames`), and its values for all.

    Pydantic gives a key's pattern as `patternProperties`, which leaves a key that doesn't match it unconstrained.
    """
    ((pattern, value),) = schema.pop("patternProperties").items()
    schema["propertyNames"] = {"pattern": pattern}
    schema["additionalProperties"] = value


EntityRefs = dict[IRI, EntityRef]
"""An `entities` map: the name and page of each IRI an object mentions, by IRI."""


def entity_refs(iris: Iterable[IRI], links: Mapping[IRI, EntityLink]) -> dict[IRI, EntityRef]:
    """Return an `entities` map: each IRI's name, page and deprecation, by IRI, from the links read for them."""
    found = {iri: links.get(iri) or no_link(iri) for iri in iris}
    return {
        iri: EntityRef(name=shown_name(iri, links), href=link.href, deprecated=link.deprecated)
        for iri, link in found.items()
    }


class IRIValue(Documented, BaseModel):
    """An annotation's value that's an IRI (`browl.annotations.IRIValue`).

    Attributes:
        type: Always `iri`.
        iri: The IRI.
        annotations: Its axiom annotations (DESIGN.md §2.8, Axiom annotations).
    """

    model_config = ConfigDict(frozen=True)

    type: Literal["iri"] = "iri"
    iri: IRI
    annotations: list[owl.Annotation] = []


class LiteralValue(Documented, BaseModel):
    """An annotation's value that's a literal (`browl.annotations.LiteralValue`).

    Attributes:
        type: Always `literal`.
        lexical: Its lexical form.
        datatype: Its datatype's IRI.
        language: Its language tag, lowercased, if it has one.
        direction: Its base direction, `ltr` or `rtl`, if it has one (RDF 1.2).
        annotations: Its axiom annotations (DESIGN.md §2.8, Axiom annotations).
    """

    model_config = ConfigDict(frozen=True)

    type: Literal["literal"] = "literal"
    lexical: str
    datatype: IRI
    language: LanguageTag | None = None
    direction: Literal["ltr", "rtl"] | None = None
    annotations: list[owl.Annotation] = []


type AnnotationValue = Annotated[IRIValue | LiteralValue, Field(discriminator="type")]
"""An annotation's value in the annotations panel."""


class AnnotationGroup(Documented, BaseModel):
    """An annotation property's values on an entity (`browl.annotations.AnnotationGroup`).

    Attributes:
        property: The annotation property's IRI.
        values: Its values, in the order the panel shows them.
    """

    model_config = ConfigDict(frozen=True)

    property: IRI
    values: list[AnnotationValue]


def _annotation_value(value: browl.annotations.AnnotationValue) -> AnnotationValue:
    annotations = list(value.annotations)
    if isinstance(value, browl.annotations.IRIValue):
        return IRIValue(iri=value.iri, annotations=annotations)
    return LiteralValue(
        lexical=value.lexical,
        datatype=value.datatype,
        language=value.language,
        direction=value.direction,
        annotations=annotations,
    )


def annotation_groups(groups: Iterable[browl.annotations.AnnotationGroup] | None) -> list[AnnotationGroup] | None:
    """Return an annotations panel's groups as the API gives them; None for none."""
    if groups is None:
        return None
    return [
        AnnotationGroup(property=group.property, values=[_annotation_value(value) for value in group.values])
        for group in groups
    ]


class AnnotationsPanel(Documented, BaseModel):
    """An annotations panel, an entity's or the ontology's: the values, by property, with their axiom annotations.

    Attributes:
        groups: The annotations, by property, each value with its axiom annotations, as the panel orders them; None if
            they couldn't be read, or are too many to show.
        too_many: Whether they're too many to show: more than `browl.annotations.MAX_ANNOTATIONS` (1,000).
        annotations_left_out: Why the values are without their axiom annotations, if they are; else None.
        entities: The name and page of each IRI they mention, properties included, by IRI.
    """

    model_config = ConfigDict(frozen=True)

    groups: list[AnnotationGroup] | None
    too_many: bool = False
    annotations_left_out: LeftOut | None = None
    entities: EntityRefs


def annotations_panel(panel: browl.overview.AnnotationsPanel, links: Mapping[IRI, EntityLink]) -> AnnotationsPanel:
    """Return an annotations panel as the API gives it, with the links read for the IRIs it mentions."""
    return AnnotationsPanel(
        groups=annotation_groups(panel.groups),
        too_many=panel.too_many,
        annotations_left_out=left_out(panel.annotations_left_out),
        entities=entity_refs((link.iri for link in links.values()), links),
    )


class Ontology(Documented, BaseModel):
    """The served ontology, as its home page shows it (`browl.home.Home`), and its count of datatypes.

    Attributes:
        meta: Its IRIs, title, version info, reasoner and load time.
        entity_counts: How many entities have each type; a type with none has no key. An entity of several types counts
            once for each. Each is the `total` of the type's own list route, such as `classes` or `datatypes`, but for
            annotation properties: `annotation-properties` also lists those the ontology uses but doesn't declare,
            which aren't counted here unless they're OWL's built-in ones, such as `rdfs:label`.
        axiom_counts: How many of the ontology's own axioms, without its imports, there are of each kind.
        prefixes: The prefixes the site's CURIEs use, name → namespace, by name: the first
            `browl.home.MAX_PREFIXES` (1,000). A CURIE stands for its prefix's namespace followed by what's after its
            first colon.
        prefix_count: How many prefixes there are in all.
        triples: How many triples the ontology holds, without its imports; None if unknown.
        imports: Its imports, direct and indirect, each loaded, with its triple count, or dropped, with why; None if
            unknown.
        annotations: Its annotations panel.
        downloads: The versions of it to download, as its home page offers them: the one served first, at the
            `served` routes, whose URLs stay the same from load to load; then the others that exist, at their
            version's routes. Each version's plain form, at `href`, is sent gzipped to a client that accepts gzip
            (`Content-Encoding`); its gzipped form is at `gzip_href`.
    """

    model_config = ConfigDict(frozen=True)

    meta: Annotated[browl.derived.Meta, Described(browl.derived.Meta)]
    entity_counts: dict[OWLEntityType, PositiveInt]
    axiom_counts: dict[AxiomCountKind, NonNegativeInt]
    prefixes: dict[PrefixName, IRI] = Field(json_schema_extra=_keyed_by_pattern)
    prefix_count: NonNegativeInt
    triples: NonNegativeInt | None
    imports: list[Annotated[ImportResult, Described(ImportResult)]] | None
    annotations: AnnotationsPanel
    downloads: list[Annotated[Download, Described(Download)]]


class LinkedEntity(Documented, BaseModel):
    """An entity named, with a link to its page: the fields of every model that is one.

    Attributes:
        iri: Its IRI.
        name: Its name, as its page shows it: its display name, else its IRI.
        href: Its page's root-relative link.
        deprecated: Whether it's deprecated: its IRI is annotated `owl:deprecated` true. The pages show its name
            struck through.
    """

    model_config = ConfigDict(frozen=True)

    iri: IRI
    name: str
    href: str | None
    deprecated: bool = False


class EntityHeader(LinkedEntity):
    """An entity page's header.

    Attributes:
        iri: Its IRI.
        curie: Its CURIE: its IRI, with the namespace of one of the site's prefixes (`ontology`'s `prefixes`) replaced
            by the prefix's name and a colon. None if no prefix covers it.
        name: Its display name, else its IRI, as its page shows it.
        href: Its page's root-relative link.
        types: Its types; a punned IRI has several.
        undeclared: Whether it's an annotation property the ontology uses but doesn't declare, though OWL 2 DL
            requires it to; never a built-in one, such as `rdfs:label`.
        equivalents: The other members of its class's equivalence group, by IRI, if it's in one: those its axioms
            state, and those the group implies.
        more_equivalents: Whether the group has more members than `browl.overview.MAX_EQUIVALENTS` (1,000), left out.
    """

    curie: Curie | None
    types: list[EntityType]
    undeclared: bool = False
    equivalents: list[EntityLink]
    more_equivalents: bool = False


class AxiomSection(Documented, BaseModel):
    """A section of an entity's frame (SubClass Of, Equivalent To, …), with its axioms.

    Attributes:
        section: The section.
        label: Its label, as the panel shows it.
        entity_kind: The kind of entity it's for, e.g. `class`; None for Other axioms. A punned IRI has sections for
            each kind.
        property: For an individual's property assertions, the property whose values its axioms give; else None.
        axioms: Its stated axioms, whole, each once, with exactly its own annotations, in the order shown: an axiom the
            frame shows on several lines (`EquivalentClasses(A B C)` under A's Equivalent To) once, and axioms the frame
            merges into one line (differing only in annotations, or stating the same equivalent) each.
        implied_equivalents: Under Equivalent To, the IRIs of the equivalent classes that no axiom states, only the
            class's equivalence group implies, through a chain of equivalences or a cycle of subclass axioms; else
            empty.
    """

    model_config = ConfigDict(frozen=True)

    section: Section
    label: str
    entity_kind: OWLEntityType | None
    property: EntityLink | None = None
    axioms: list[owl.AnyAxiom]
    implied_equivalents: list[IRI] = []


class EntityAxioms(Documented, BaseModel):
    """An entity's logical-axioms panel: its frame's sections, an individual's property assertions among them.

    Attributes:
        iri: The entity's IRI.
        sections: The sections, in the order shown; None if the axioms couldn't be read, or are too many to show.
        too_many: Whether they're too many to show: more than `browl.axioms.MAX_AXIOMS` (1,000).
        more_equivalents: Whether the class's equivalence group has more members than are shown as implied.
        annotations_left_out: Why the axioms are without their annotations, if they are; else None.
        entities: The name and page of each IRI the sections' axioms, their annotations and implied equivalents
            mention, by IRI.
    """

    model_config = ConfigDict(frozen=True)

    iri: IRI
    sections: list[AxiomSection] | None
    too_many: bool = False
    more_equivalents: bool = False
    annotations_left_out: LeftOut | None = None
    entities: EntityRefs


class HierarchyNode(LinkedEntity):
    """A node of a hierarchy: an entity, or a group of equivalent classes, which its representative stands for.

    Attributes:
        iri: Its representative's IRI.
        name: Its representative's name.
        href: Its representative's page's root-relative link.
        equivalents: The other members of its equivalence group, by name, the first `browl.api.MAX_NODE_EQUIVALENTS`
            (100); empty if it's no group.
        equivalent_count: How many other members its group has in all.
        more_equivalents: Whether its group has more other members than `equivalents` lists.
        children: How many immediate children it has.
        descendants: How many distinct descendants it has.
        undeclared: Whether its representative is an annotation property the ontology uses but doesn't declare, though
            OWL 2 DL requires it to.
        undeclared_equivalents: The IRIs of the `equivalents` that are such annotation properties; a declared member
            doesn't make the others declared.
    """

    equivalents: list[EntityLink]
    equivalent_count: NonNegativeInt = 0
    more_equivalents: bool = False
    children: NonNegativeInt
    descendants: NonNegativeInt
    undeclared: bool = False
    undeclared_equivalents: list[IRI] = []


class Parents(Documented, BaseModel):
    """An entity's direct parents in a hierarchy.

    Attributes:
        iri: The entity's IRI.
        hierarchy: The hierarchy.
        parents: The parents, by name.
        more: Whether it has more than `browl.hierarchy.MAX_ANCESTORS` (300), left out.
    """

    model_config = ConfigDict(frozen=True)

    iri: IRI
    hierarchy: Hierarchy
    parents: list[HierarchyNode]
    more: bool = False


class UsageGroup(Documented, BaseModel):
    """A subject's usages of the entity, from its Usage tab, or those with no single subject: a page's item.

    Attributes:
        subject: The entity whose axioms they are, or an IRI that's no entity's; None for those with no single subject.
        usages: How many usages the subject has in all. Its axioms are those of its first
            `browl.usage_tab.PAGE_USAGES` (50), so they may be fewer.
        more: Whether the subject has more usages than those whose axioms are given; `entity/usage/subject` gives them
            all.
        axioms: The axioms, whole, each with its annotations.
    """

    model_config = ConfigDict(frozen=True)

    subject: EntityLink | None
    usages: NonNegativeInt
    more: bool
    axioms: list[owl.AnyAxiom]


class UsagePage(Page[UsageGroup]):
    """A page of an entity's Usage tab, by subject: `page_size` and `total` count subjects, as `items` holds them.

    The usages with no single subject count as one subject.

    Attributes:
        usages: How many usages the entity has in all, as its Usage tab's label counts them; some may not be listed.
        annotations_left_out: Why the axioms are without their annotations, if they are; else None.
        entities: The name and page of each IRI the page's axioms and their annotations mention, by IRI.
    """

    usages: NonNegativeInt
    annotations_left_out: LeftOut | None = None
    entities: EntityRefs


class SubjectUsagePage(Page[owl.AnyAxiom]):
    """A page of one subject's usages of an entity, or of those with no single subject.

    `page_size` and `total` count usages, as the RDF states them. `items` holds their axioms, whole, with their
    annotations: one each, but usages on the page that state the same axiom share one.

    Attributes:
        subject: The entity whose axioms they are, or an IRI that's no entity's; None for those with no single subject.
        annotations_left_out: Why the axioms are without their annotations, if they are; else None.
        entities: The name and page of each IRI the page's axioms and their annotations mention, by IRI.
    """

    subject: EntityLink | None
    annotations_left_out: LeftOut | None = None
    entities: EntityRefs


class Individual(LinkedEntity):
    """A named individual, in a class's Individuals tab.

    Attributes:
        iri: Its IRI.
        name: Its name.
        href: Its page's root-relative link.
        types: Its first `browl.individuals.MAX_MEMBER_TYPES` (5) types by name, but the class whose tab it's on.
        more_types: How many more types it has.
    """

    types: list[EntityLink]
    more_types: NonNegativeInt


class IndividualTypes(Documented, BaseModel):
    """An individual's direct named types, as its hierarchy column reads them.

    Attributes:
        iri: The individual's IRI.
        types: Its types, by IRI, at most `browl.hierarchy.MAX_ANCESTORS` (300).
        more: Whether it may have more, left out.
    """

    model_config = ConfigDict(frozen=True)

    iri: IRI
    types: list[EntityLink]
    more: bool = False


class ListedEntity(LinkedEntity):
    """An entity in a list of the ontology's entities.

    A punned IRI, one with several types, is one entity here: it's listed once, with all its types, in the list of each.

    Attributes:
        name: Its name, as its page shows it: its display name, else its IRI. At most `browl.pages.MAX_NAME_CHARS`
            (300) characters: a longer one is cut short, and ends with "…".
        name_truncated: Whether `name` was cut short. `entity/annotations` gives the whole label, but not for an IRI
            that's only a datatype, which has no page.
        href: Its page's root-relative link; None if it's only a datatype, which has no page.
        curie: Its CURIE: its IRI, with the namespace of one of the site's prefixes (`ontology`'s `prefixes`) replaced
            by the prefix's name and a colon. None if no prefix covers it.
        types: Its types as an OWL entity, all of them, whichever were asked for.
        undeclared: Whether it's an annotation property the ontology uses but doesn't declare, though OWL 2 DL
            requires it to; never a built-in one, such as `rdfs:label`.
    """

    name_truncated: bool
    curie: Curie | None
    types: list[OWLEntityType]
    undeclared: bool = False


class ListedIndividual(ListedEntity):
    """A named individual in a list of the ontology's entities, whichever types were asked for.

    So is a punned IRI that's a named individual among its types.

    Attributes:
        class_types: The first `browl.individuals.MAX_MEMBER_TYPES` (5), by name, of the named classes it's directly an
            instance of; empty if there are none.
        more_class_types: How many more such classes there are; `individual/types` gives them all.
    """

    class_types: list[EntityLink]
    more_class_types: NonNegativeInt


type AnyListedEntity = ListedIndividual | ListedEntity
"""An entity in a list, as its own model: only a named individual has class types."""


class PropertyRef(Documented, BaseModel):
    """A property a search matched through.

    Attributes:
        iri: Its IRI.
        name: Its name, as this site shows it, e.g. "exact synonym"; if it has none, its CURIE, or else its IRI.
    """

    model_config = ConfigDict(frozen=True)

    iri: IRI
    name: str


class SearchableProperty(PropertyRef):
    """A property whose values `search` can search.

    Attributes:
        iri: Its IRI, which `search` takes as `property=`.
        name: Its name, as in `search`'s results; if it has none, its CURIE, or else its IRI.
        by_default: Whether `search` searches it when no `property=` is given.
        values: How many text values it has itself, on entities. IRIs, dates and numbers aren't counted.
        sub_values: How many values its sub-properties have, at any depth. Searching it searches those too, unless
            `values=direct`.
    """

    by_default: bool
    values: NonNegativeInt
    sub_values: NonNegativeInt


class SearchResult(LinkedEntity):
    """An entity a search found, with its best-matching value, or the CURIE or IRI it matched by.

    Attributes:
        iri: Its IRI; a punned IRI is one result.
        name: Its name.
        href: Its page's root-relative link.
        curie: Its CURIE: its IRI, with the namespace of one of the site's prefixes (`ontology`'s `prefixes`) replaced
            by the prefix's name and a colon. None if no prefix covers it.
        types: Its types that the query's `type=` allows.
        undeclared: Whether it's an annotation property the ontology uses but doesn't declare, though OWL 2 DL
            requires it to; never a built-in one, such as `rdfs:label`.
        value: The value matched, as written; for a match by CURIE, the CURIE, with its prefix as the site maps it;
            for a match by IRI, the IRI.
        language: The value's language tag; None if it has none.
        property: The property the value is asserted with; None for a match by CURIE or IRI.
        matched_by: What it matched by. One whose IRI or CURIE is the query comes first.
        exact: Whether the value is the whole query, once normalized, rather than a prefix match; for a CURIE or IRI,
            whether it's the query, without surrounding whitespace, rather than a CURIE it starts, or a word of one.
    """

    curie: Curie | None
    types: list[EntityType]
    undeclared: bool = False
    value: str
    language: LanguageTag | None
    property: PropertyRef | None
    matched_by: MatchedBy
    exact: bool


class CommonMatch(Documented, BaseModel):
    """A common value that matches the query: on too many entities to list, so counted, not listed (DESIGN.md §2.6).

    A name-like value on more than 10% of the ontology's entities, and on at least 1,000 of them
    (`browl.search.COMMON_SHARE`, `COMMON_MIN`), tells no entities apart, so search doesn't index it entity by entity:
    NCBITaxon's `GC_ID:1` database cross-reference, on 2.3 M classes, is one. A query matches it as it matches other
    values, with the same `match=`, `type=`, `property=`, `values=` and `deprecated=`, and gets it here, with counts,
    rather than as results: none of `items` is there for it, and `total` doesn't count it. Most ontologies have none.

    Attributes:
        value: The value, as written.
        property: The property it's asserted with.
        type_counts: How many entities of each type have it, among those `type=` and `deprecated=` allow, e.g.
            `{"class": 2291619}`.
        exact: Whether it's the whole query, once normalized, rather than a prefix match.
    """

    model_config = ConfigDict(frozen=True)

    value: str
    property: PropertyRef
    type_counts: dict[EntityType, NonNegativeInt]
    exact: bool


class SearchPage(Page[SearchResult]):
    """A page of search results, best first; `total` counts at most `browl.search.MAX_COUNT` (1,101).

    Attributes:
        common: The common values that match (`CommonMatch`), best first: on the first page only, and empty on later
            ones; they aren't among `items`, nor counted in `total`.
    """

    common: list[CommonMatch] = []


class MentionsRequest(Documented, BaseModel):
    """A text whose mentions of entities to find, and which to find. Any other field is refused.

    Attributes:
        text: The text. The longest accepted is a setting of the site, 100,000 characters by default.
        language: The text's language tag, such as `en`, if known: names tagged with another language aren't found.
        names: Whether to find entities by name, or only by IRI, CURIE and ID.
        type: The entity types to find, e.g. `class`. If left out, all but `ontology`, because the ontology's own short
            annotations, such as credits, would count as its names. Entities of other types are as if the ontology
            didn't have them. To leave out relations such as "contains", leave out the property types.
        property: The IRIs of the properties whose values are names to find; their sub-properties' values are too. If
            left out, the properties by which this site's own pages link names. Only properties that `search/properties`
            marks `by_default`, and their sub-properties, have names to find. A property is refused if neither it nor
            any of its sub-properties is one of those.
        low_confidence: Whether to also find names whose confidence is `low`, such as broad synonyms. It changes
            nothing if `property` is given, as the names of the properties listed are found whatever their confidence.
        stop_words: Whether to find names made only of common English words, such as "with". If not, they're as if the
            ontology didn't have them, so they can't hide a mention that overlaps them.
        deprecated: Whether to give mentions that name only deprecated entities. If not, their text is still taken: a
            shorter name within it isn't found instead.
        units: What each mention's `offset` and `length` count.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    text: Annotated[str, AfterValidator(encodable)]
    language: Annotated[str, AfterValidator(_language), Field(examples=list(LANGUAGE_TAG_EXAMPLES))] | None = None
    names: bool = True
    type: Annotated[list[EntityType], Field(min_length=1, max_length=len(EntityType))] = [
        api_value(EntityType, type_) for type_ in MENTIONED_TYPES
    ]
    property: Annotated[list[IRI], Field(min_length=1, max_length=MAX_MENTION_PROPERTIES)] | None = None
    low_confidence: bool = False
    stop_words: bool = True
    deprecated: bool = True
    units: TextUnits = TextUnits.CODE_POINTS

    @model_validator(mode="after")
    def _names_wanted(self) -> Self:
        if not self.names and (self.property is not None or self.low_confidence):
            raise ValueError("property and low_confidence choose names, so they can't be given with names=false")
        return self


class MentionName(Documented, BaseModel):
    """A name that a text has, as the ontology gives it.

    Attributes:
        entity: The IRI of the entity it's a name of.
        value: The name, as written in the ontology. If it has more than `browl.api_mentions.MAX_VALUE_CHARS` (1,000)
            characters, it's cut short to that many, the last a "…".
        value_truncated: Whether `value` was cut short.
        property: The IRI of the property it's asserted with.
        language: Its language tag; null if it has none.
        confidence: How far it can be taken to mean the entity, by its property. `exact`: the property gives names of
            the entity itself, such as labels. `low`: this site rates the property as one whose values often name
            something else, such as broad synonyms.
        stop_word: Whether it's made only of common English words, such as "with" or "in", so that the text may well not
            mean the entity. It doesn't lower `confidence`.
    """

    model_config = ConfigDict(frozen=True)

    entity: IRI
    value: str
    value_truncated: bool = False
    property: IRI
    language: LanguageTag | None
    confidence: NameConfidence
    stop_word: bool


class MentionMatch(Documented, BaseModel):
    """What one or more mentions match.

    Attributes:
        matched_by: What in the text matched. `name`: a name of the entity, such as a label or synonym. `curie`: its
            CURIE, exactly. `iri`: its IRI, exactly. `id`: another ID of its own, which is the end of its IRI or a value
            of an ID property, or any of its IDs written differently, such as in another case.
        entities: The IRIs of the entities it names. If they're several, the text doesn't tell which is meant.
        more_entities: Whether the text can mean other entities too, which aren't listed. At most
            `browl.mentions.MAX_ENTITIES` (50) are.
        names: The names that matched, if `matched_by` is `name`; else empty, as a match by ID is certain. An entity can
            have several. If there are very many, only the first of each entity's is given.
    """

    model_config = ConfigDict(frozen=True)

    matched_by: MentionMatchedBy
    entities: list[IRI]
    more_entities: bool = False
    names: list[MentionName]


class TextMention(Documented, BaseModel):
    """A place in the text that mentions an entity, or one of several.

    Attributes:
        offset: Where it starts in the text as sent, from 0, in the `units` asked for.
        length: How long it is there, in the same units.
        match: What it matches: an index into `matches`, from 0.
    """

    model_config = ConfigDict(frozen=True)

    offset: NonNegativeInt
    length: PositiveInt
    match: NonNegativeInt


class MentionedEntity(EntityRef):
    """An entity that a text mentions.

    Attributes:
        name: Its name, as its page shows it: its display name, else its IRI, cut short if it's long.
        href: Its page's root-relative link.
        deprecated: Whether it's deprecated: its IRI is annotated `owl:deprecated` true. A mention names deprecated
            entities only if it names no current one.
        curie: Its CURIE; null if no prefix covers it.
        types: Its types, all of them, whichever were asked for; a punned IRI has several.
    """

    curie: Curie | None
    types: list[EntityType]


class Mentions(Documented, BaseModel):
    """The mentions of entities in a text.

    Attributes:
        mentions: The mentions, in the text's order. No two overlap: of overlapping matches, the longest is given.
        matches: What they match, each once, however often the text has it.
        entities: The entities that the matches name, by IRI.
        units: What each `offset` and `length`, and `next_offset`, count: the `units` asked for.
        next_offset: Null if every mention is given. If they'd make the response too large, the offset of the first
            mention left out. To get the rest, send the text from there on, and add this number to each `offset` of the
            next response. If it's 0, the mention at the start of the text is too large to give, even alone.
    """

    model_config = ConfigDict(frozen=True)

    mentions: list[TextMention]
    matches: list[MentionMatch]
    entities: dict[IRI, MentionedEntity]
    units: TextUnits
    next_offset: NonNegativeInt | None = None


def _link(iri: IRI, links: Mapping[IRI, EntityLink]) -> EntityLink:
    return links.get(iri) or no_link(iri)


def axiom_iris(axioms: Iterable[owl.Axiom]) -> list[IRI]:
    """Return the IRIs axioms and their annotations mention, each once, in order."""
    return list(dict.fromkeys(iri for axiom in axioms for iri in axiom.iris()))


def _section(group: AxiomGroup, links: Mapping[IRI, EntityLink]) -> AxiomSection:
    # Each stated axiom once, with exactly its own annotations, in the order of the first line that shows it: a line
    # may show several (`FrameLine.stated`), and an n-ary axiom is on several lines. A line with no axiom is an implied
    # equivalent.
    axioms = dict.fromkeys(axiom for line in group.lines for axiom in line.stated)
    implied: list[IRI] = [
        operand.iri
        for line in group.lines
        if line.axiom is None
        for operand in line.operands
        if isinstance(operand, owl.Entity)
    ]
    return AxiomSection(
        section=api_value(Section, group.section),
        label=group.label,
        entity_kind=None if group.kind is None else api_value(OWLEntityType, group.kind),
        property=None if group.property is None else _link(group.property.iri, links),
        axioms=list(axioms),
        implied_equivalents=implied,
    )


def axiom_sections(
    groups: Iterable[AxiomGroup], links: Mapping[IRI, EntityLink]
) -> tuple[list[AxiomSection], dict[IRI, EntityRef]]:
    """Return a frame's sections (`browl.frames.frame_groups`), their axioms whole, and the `entities` map for them."""
    sections = [_section(group, links) for group in groups]
    axioms = [axiom for section in sections for axiom in section.axioms]
    implied = [iri for section in sections for iri in section.implied_equivalents]
    return sections, entity_refs(dict.fromkeys([*axiom_iris(axioms), *implied]), links)


def hierarchy_node(node: TreeNode) -> HierarchyNode:
    """Return a hierarchy node as the API gives it."""
    return HierarchyNode(
        iri=node.link.iri,
        name=node.link.name,
        href=node.link.href,
        deprecated=node.link.deprecated,
        equivalents=node.equivalents,
        equivalent_count=len(node.equivalents) + node.more_equivalents,
        more_equivalents=node.more_equivalents > 0,
        children=node.children,
        descendants=node.descendants,
        undeclared=node.undeclared,
        undeclared_equivalents=[link.iri for link in node.equivalents if link.iri in node.undeclared_equivalents],
    )


def _listed_entity(entity: browl.entity_lists.EntityRow, links: Mapping[IRI, EntityLink]) -> AnyListedEntity:
    """Return a listed entity as the API gives it: a `ListedIndividual` if it's a named individual."""
    types = [api_value(OWLEntityType, kind) for kind in entity.kinds]
    if isinstance(entity, browl.entity_lists.IndividualRow):
        return ListedIndividual(
            iri=entity.iri,
            name=entity.name,
            name_truncated=entity.name_truncated,
            href=entity.href,
            deprecated=entity.deprecated,
            curie=entity.curie,
            types=types,
            undeclared=entity.undeclared,
            class_types=linked(entity.class_types.iris, links),
            more_class_types=entity.class_types.more,
        )
    return ListedEntity(
        iri=entity.iri,
        name=entity.name,
        name_truncated=entity.name_truncated,
        href=entity.href,
        deprecated=entity.deprecated,
        curie=entity.curie,
        types=types,
        undeclared=entity.undeclared,
    )


def entity_list_page(found: browl.entity_lists.ListPage, page: int, page_size: int) -> Page[AnyListedEntity]:
    """Return a page of an entity list, by its number and size, as the API gives it."""
    items = [_listed_entity(entity, found.links) for entity in found.entities]
    return Page[AnyListedEntity](page=page, page_size=page_size, total=found.total, items=items)


def linked(iris: Iterable[IRI], links: Mapping[IRI, EntityLink]) -> list[EntityLink]:
    """Return IRIs' links, an IRI without a page as text (`browl.links.no_link`)."""
    return [_link(iri, links) for iri in iris]


def bad_parameters_as_400(schema: dict[str, Any], api_root: str) -> dict[str, Any]:
    """Return an OpenAPI schema whose API routes give a bad parameter as 400 (`BAD_PARAMETER`), as they answer it.

    FastAPI documents 422 for a parameter that fails validation, but the API answers it with 400, as it does one its
    routes refuse themselves (`browl.api.validation_error`); routes outside `api_root` keep FastAPI's 422. An error has
    only the fields the API gives (`BAD_PARAMETER_FIELDS`); the 422s share its schema, so don't mention their others.
    """
    if (error := schema.get("components", {}).get("schemas", {}).get("ValidationError")) is not None:
        error["properties"] = {name: error["properties"][name] for name in sorted(BAD_PARAMETER_FIELDS)}
    for path, operations in schema.get("paths", {}).items():
        if path != api_root and not path.startswith(f"{api_root}/"):
            continue
        for operation in operations.values():
            responses = operation.get("responses", {})
            if responses.pop("422", None) is not None:
                responses["400"] = BAD_PARAMETER
    return schema


def named_unions(schema: dict[str, Any]) -> dict[str, Any]:
    """Return an OpenAPI schema with each union of `NAMED_UNIONS` a schema of its own, which its uses reference.

    Pydantic writes a union out in full wherever a field has it, so class expressions, which nest class expressions,
    refer to each other directly: a tool that inlines references, cutting each chain only where a schema repeats in
    it, builds a tree with a branch for each order of the union's members, more than any browser can. Swagger UI does,
    when an operation whose response has axioms is opened, and freezes. Through a named union, each chain repeats the
    union's schema within two steps.
    """
    kinds = {_union_kinds(TypeAdapter(union).json_schema()): name for name, union in NAMED_UNIONS.items()}
    named: dict[str, dict[str, Any]] = {}

    def walk(node: Any) -> Any:
        if isinstance(node, list):
            return [walk(each) for each in node]
        if not isinstance(node, dict):
            return node
        name = kinds.get(_union_kinds(node))
        if name is None:
            return {key: walk(value) for key, value in node.items()}
        union = ("oneOf", "discriminator")
        named.setdefault(name, {key: walk(node[key]) for key in union})
        return {"$ref": f"#/components/schemas/{name}"} | {
            key: walk(value) for key, value in node.items() if key not in union
        }

    walked: dict[str, Any] = walk(schema)
    if named:
        components = walked.setdefault("components", {})
        components["schemas"] = dict(sorted((components.get("schemas", {}) | named).items()))
    return walked


def _union_kinds(node: dict[str, Any]) -> frozenset[str] | None:
    """Return the `type` values of a discriminated union's schema's members; None if it's no such union's."""
    discriminator = node.get("discriminator")
    if not isinstance(discriminator, dict) or discriminator.get("propertyName") != "type" or "oneOf" not in node:
        return None
    return frozenset(discriminator.get("mapping", {}))
