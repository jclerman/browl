"""The JSON API's response models (DESIGN.md §2.13, JSON API), and their conversion from the pages' data.

The pages' own models (`browl.overview`, `browl.hierarchy`, `browl.usage_tab`, `browl.individuals`, `browl.search`)
hold what each panel shows; these give the same data in a stable shape. An axiom is a model of its own kind
(`AXIOM_MODELS`), each a subclass of `Axiom`, served as `AnyAxiom`, a union discriminated by `kind`, so the OpenAPI
schema documents every kind.

The API spells every enumerated value it gives or takes in lower case, its words joined by dashes (`kebab`), as in
`object-property` or `sub-class-of`, whatever the pages' own enums store: `EntityType`, `EntityKind`, `Section`,
`LeftOut` and `AxiomCountKind` are the API's, each member named as its source's (`api_value`). An axiom's `kind`, and
the `type` of a node within it, keep their OWL 2 functional-syntax names (`SubClassOf`, `Annotation`).
"""

import functools
import operator
import re
import typing
from collections.abc import Iterable, Mapping
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, create_model

import browl.annotations
import browl.axioms
import browl.derived
import browl.frames
from browl import owl
from browl.frames import AxiomGroup, FrameLine
from browl.hierarchy import TreeNode
from browl.jobtypes import ImportResult
from browl.links import EntityLink, no_link
from browl.overview import AnnotationsPanel as PanelAnnotations
from browl.overview import shown_name

API_TITLE = "browl JSON API"
"""The title of the API's OpenAPI schema and docs page."""


def kebab(name: str) -> str:
    """Return an enum's value as the API spells it: in lower case, its words joined by dashes.

    Examples:
        >>> kebab("ObjectProperty"), kebab("sub_class_of"), kebab("class")
        ('object-property', 'sub-class-of', 'class')
    """
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "-", name).replace("_", "-").lower()


def api_value[E: StrEnum](enum: type[E], value: StrEnum) -> E:
    """Return the member of an API enum named as a source enum's member is, e.g. `EntityType.OBJECT_PROPERTY`."""
    return enum[value.name]


class EntityType(StrEnum):
    """An entity's type (`browl.derived.EntityType`), as the API spells it, a punned IRI's each.

    The same words name an axiom section's `EntityKind`, which adds `datatype`.
    """

    ONTOLOGY = "ontology"
    CLASS = "class"
    OBJECT_PROPERTY = "object-property"
    DATA_PROPERTY = "data-property"
    ANNOTATION_PROPERTY = "annotation-property"
    NAMED_INDIVIDUAL = "named-individual"


class EntityKind(StrEnum):
    """An entity's kind in OWL (`browl.owl.EntityKind`), as the API spells it, in the words of `EntityType`."""

    CLASS = "class"
    DATATYPE = "datatype"
    OBJECT_PROPERTY = "object-property"
    DATA_PROPERTY = "data-property"
    ANNOTATION_PROPERTY = "annotation-property"
    NAMED_INDIVIDUAL = "named-individual"


class Section(StrEnum):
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


class LeftOut(StrEnum):
    """Why a panel's axiom annotations are left out (`browl.axioms.LeftOut`): too many to show, or unreadable."""

    TOO_MANY = "too-many"
    FAILED = "failed"


class AxiomCountKind(StrEnum):
    """A kind of axiom the ontology's counts count (`browl.derived.AxiomKind`), as the API spells it."""

    LOGICAL = "logical"
    DECLARATION = "declaration"
    ANNOTATION = "annotation"
    DATATYPE_DEFINITION = "datatype-definition"


API_ENUMS: dict[type[StrEnum], type[StrEnum]] = {
    EntityType: browl.derived.EntityType,
    EntityKind: owl.EntityKind,
    Section: browl.frames.Section,
    LeftOut: browl.axioms.LeftOut,
    AxiomCountKind: browl.derived.AxiomKind,
}
"""Each API enum, with the enum whose values it spells (`kebab`), member for member."""


def left_out(value: browl.axioms.LeftOut | None) -> LeftOut | None:
    """Return why a panel's axiom annotations are left out as the API spells it; None if they aren't."""
    return None if value is None else api_value(LeftOut, value)


class Info(BaseModel):
    """browl's own name and version.

    Attributes:
        name: Always "browl".
        version: Its version (`browl.__version__`), which changes at a release.
    """

    model_config = ConfigDict(frozen=True)

    name: str
    version: str


class Page[T](BaseModel):
    """One page of a paged route's items.

    Attributes:
        page: The page's number, from 1.
        page_size: How many items a page holds, but the last.
        total: How many items there are in all, or, if `total_exact` is false, at least.
        total_exact: Whether `total` is exact: false where counting stops early, as search's does.
        items: The page's items.
    """

    model_config = ConfigDict(frozen=True)

    page: int
    page_size: int
    total: int
    total_exact: bool = True
    items: list[T]


class EntityRef(BaseModel):
    """How the API names an IRI that an object mentions, and where its page is: a value of an `entities` map.

    Attributes:
        name: The name the pages show for it: an entity's display name, else its IRI; for an IRI with no page here, in
            a standard vocabulary, its prefixed name (`rdfs:label`), else the IRI.
        href: Its page's root-relative link; None if it has no page here.
    """

    model_config = ConfigDict(frozen=True)

    name: str
    href: str | None


def entity_refs(iris: Iterable[str], links: Mapping[str, EntityLink]) -> dict[str, EntityRef]:
    """Return an `entities` map: each IRI's name and page, by IRI, from the links read for them."""
    return {
        iri: EntityRef(name=shown_name(iri, links), href=None if (link := links.get(iri)) is None else link.href)
        for iri in iris
    }


class AnnotationProperty(BaseModel):
    """An annotation's property: an entity node (`browl.owl.Entity`), whose kind is always `annotation-property`.

    Attributes:
        type: Always `Entity`, its node type.
        kind: Always `annotation-property`.
        iri: Its IRI.
    """

    model_config = ConfigDict(frozen=True)

    type: Literal[owl.NodeType.ENTITY] = owl.NodeType.ENTITY
    kind: Literal[EntityKind.ANNOTATION_PROPERTY] = EntityKind.ANNOTATION_PROPERTY
    iri: str


class AxiomAnnotation(BaseModel):
    """An annotation of an axiom, or of another annotation (`browl.owl.Annotation`), with those nested on it.

    Attributes:
        type: Always `Annotation`, its node type.
        property: The annotation property.
        value: The value: an IRI, an anonymous individual or a literal, as an OWL node.
        annotations: The annotation's own annotations.
    """

    model_config = ConfigDict(frozen=True)

    type: Literal[owl.NodeType.ANNOTATION] = owl.NodeType.ANNOTATION
    property: AnnotationProperty
    value: owl.AnnotationValue
    annotations: list["AxiomAnnotation"] = []


def axiom_annotations(annotations: Iterable[owl.Annotation]) -> list[AxiomAnnotation]:
    """Return axiom annotations as the API gives them, nested ones within."""
    return [
        AxiomAnnotation(
            property=AnnotationProperty(iri=annotation.property.iri),
            value=annotation.value,
            annotations=axiom_annotations(annotation.annotations),
        )
        for annotation in annotations
    ]


class IRIValue(BaseModel):
    """An annotation's value that's an IRI (`browl.annotations.IRIValue`).

    Attributes:
        type: Always `iri`.
        iri: The IRI.
        annotations: Its axiom annotations (DESIGN.md §2.8, Axiom annotations).
    """

    model_config = ConfigDict(frozen=True)

    type: Literal["iri"] = "iri"
    iri: str
    annotations: list[AxiomAnnotation] = []


class LiteralValue(BaseModel):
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
    datatype: str
    language: Annotated[str, StringConstraints(pattern=r"^[a-z]+(-[a-z0-9]+)*$")] | None = None
    direction: Literal["ltr", "rtl"] | None = None
    annotations: list[AxiomAnnotation] = []


type AnnotationValue = Annotated[IRIValue | LiteralValue, Field(discriminator="type")]
"""An annotation's value in the annotations panel."""


class AnnotationGroup(BaseModel):
    """An annotation property's values on an entity (`browl.annotations.AnnotationGroup`).

    Attributes:
        property: The annotation property's IRI.
        values: Its values, in the order the panel shows them.
    """

    model_config = ConfigDict(frozen=True)

    property: str
    values: list[AnnotationValue]


def _annotation_value(value: browl.annotations.AnnotationValue) -> AnnotationValue:
    annotations = axiom_annotations(value.annotations)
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


class AnnotationsPanel(BaseModel):
    """An annotations panel: the values, by property, with their axiom annotations.

    Attributes:
        groups: The annotations, by property, each value with its axiom annotations, as the panel orders them; None if
            they couldn't be read, or are too many to show.
        too_many: Whether they're too many to show (`browl.annotations.MAX_ANNOTATIONS`).
        annotations_left_out: Why the values are without their axiom annotations, if they are; else None.
    """

    model_config = ConfigDict(frozen=True)

    groups: list[AnnotationGroup] | None
    too_many: bool = False
    annotations_left_out: LeftOut | None = None


def annotations_panel(panel: PanelAnnotations) -> AnnotationsPanel:
    """Return an annotations panel as the API gives it."""
    return AnnotationsPanel(
        groups=annotation_groups(panel.groups),
        too_many=panel.too_many,
        annotations_left_out=left_out(panel.annotations_left_out),
    )


class Ontology(BaseModel):
    """The served ontology, as its home page shows it (`browl.home.Home`).

    Attributes:
        meta: Its IRIs, title, version info, reasoner and load time.
        entity_counts: How many entities have each type, the ontology's own left out; a type with none has no key.
        axiom_counts: How many of the ontology's own axioms, without its imports, there are of each kind.
        prefixes: The prefixes the site's CURIEs use, name → namespace, by name: the first `browl.home.MAX_PREFIXES`.
        prefix_count: How many prefixes there are in all.
        triples: How many triples the ontology holds, without its imports; None if unknown.
        imports: Its imports, direct and indirect, each loaded, with its triple count, or dropped, with why; None if
            unknown.
        annotations: Its annotations panel.
        entities: The name and page of each IRI the annotations mention, their properties included, by IRI.
    """

    model_config = ConfigDict(frozen=True)

    meta: browl.derived.Meta
    entity_counts: dict[EntityType, int]
    axiom_counts: dict[AxiomCountKind, int]
    prefixes: dict[str, str]
    prefix_count: int
    triples: int | None
    imports: list[ImportResult] | None
    annotations: AnnotationsPanel
    entities: dict[str, EntityRef]


class EntityHeader(BaseModel):
    """An entity page's header.

    Attributes:
        iri: Its IRI.
        curie: Its CURIE; None if no prefix covers it.
        name: Its display name, else its IRI, as its page shows it.
        href: Its page's root-relative link.
        types: Its types; a punned IRI has several.
        equivalents: The other members of its class's equivalence group, by IRI, if it's in one: those its axioms
            state, and those the group implies.
        more_equivalents: Whether the group has more members than `browl.overview.MAX_EQUIVALENTS`, left out.
    """

    model_config = ConfigDict(frozen=True)

    iri: str
    curie: str | None
    name: str
    href: str | None
    types: list[EntityType]
    equivalents: list[EntityLink]
    more_equivalents: bool = False


class EntityAnnotations(BaseModel):
    """An entity's annotations panel (`AnnotationsPanel`), with its IRI.

    Attributes:
        iri: The entity's IRI.
        groups: Its annotations, by property, each value with its axiom annotations, as the panel orders them; None if
            they couldn't be read, or are too many to show.
        too_many: Whether they're too many to show (`browl.annotations.MAX_ANNOTATIONS`).
        annotations_left_out: Why the values are without their axiom annotations, if they are; else None.
        entities: The name and page of each IRI they mention, properties included, by IRI.
    """

    model_config = ConfigDict(frozen=True)

    iri: str
    groups: list[AnnotationGroup] | None
    too_many: bool = False
    annotations_left_out: LeftOut | None = None
    entities: dict[str, EntityRef]


class Axiom(BaseModel):
    """An axiom, as a panel shows it; each kind is a subclass (`AXIOM_MODELS`), told apart by `kind`.

    Attributes:
        kind: Its kind, by its OWL 2 functional-syntax name (`SubClassOf`), or `OtherAxiom`.
        text: It in Manchester syntax, every entity a full IRI (`<…>`), as the panel shows it: in a frame's section,
            the part after the section's keyword (a superclass's expression under SubClass Of); in the Usage tab, whole.
        entities: The name and page of each IRI it and its annotations mention, by IRI.
        annotations: Its annotations, nested ones within (DESIGN.md §2.8, Axiom annotations).
        implied: Whether it's an equivalent class that no axiom states, only the class's equivalence group implies.
    """

    model_config = ConfigDict(frozen=True)

    kind: str
    text: str
    entities: dict[str, EntityRef]
    annotations: list[AxiomAnnotation] = []
    implied: bool = False


_OTHER = owl.NodeType.OTHER_AXIOM


def _axiom_model(node: type[owl.Axiom]) -> type[Axiom]:
    kind = str(node.model_fields["type"].default)
    fields: dict[str, Any] = {"kind": (typing.Literal[kind], kind)}
    doc = f"A `{kind}` axiom."
    if kind == _OTHER:
        fields["axiom_type"] = (str, Field(description="Its kind, as the OWLAPI names it, e.g. `SWRLRule`."))
        doc = "An axiom of a kind no other model covers, such as a SWRL rule; its text is in functional syntax."
    return create_model(kind, __base__=Axiom, __doc__=doc, __module__=__name__, **fields)


AXIOM_MODELS: dict[str, type[Axiom]] = {
    model.model_fields["kind"].default: model
    for model in map(_axiom_model, typing.get_args(typing.get_args(owl.AnyAxiom)[0]))
}
"""Each axiom kind's model, by kind."""

if TYPE_CHECKING:
    AnyAxiom = Axiom
else:
    AnyAxiom = Annotated[functools.reduce(operator.or_, AXIOM_MODELS.values()), Field(discriminator="kind")]
"""Any axiom, by its kind's model."""


class AxiomSection(BaseModel):
    """A section of an entity's frame (SubClass Of, Equivalent To, …), with its axioms.

    Attributes:
        section: The section.
        label: Its label, as the panel shows it.
        entity_kind: The kind of entity it's for, e.g. `class`; None for Other axioms. A punned IRI has sections for
            each kind.
        property: For an individual's property assertions, the property whose values its axioms give; else None.
        axioms: Its axioms, in the order shown.
    """

    model_config = ConfigDict(frozen=True)

    section: Section
    label: str
    entity_kind: EntityKind | None
    property: EntityLink | None = None
    axioms: list[AnyAxiom]


class EntityAxioms(BaseModel):
    """An entity's logical-axioms panel: its frame's sections, an individual's property assertions among them.

    Attributes:
        iri: The entity's IRI.
        sections: The sections, in the order shown; None if the axioms couldn't be read, or are too many to show.
        too_many: Whether they're too many to show (`browl.axioms.MAX_AXIOMS`).
        more_equivalents: Whether the class's equivalence group has more members than are shown as implied.
        annotations_left_out: Why the axioms are without their annotations, if they are; else None.
    """

    model_config = ConfigDict(frozen=True)

    iri: str
    sections: list[AxiomSection] | None
    too_many: bool = False
    more_equivalents: bool = False
    annotations_left_out: LeftOut | None = None


class HierarchyNode(BaseModel):
    """A node of a hierarchy: an entity, or a group of equivalent classes, which its representative stands for.

    Attributes:
        iri: Its representative's IRI.
        name: Its representative's name.
        href: Its representative's page's root-relative link.
        equivalents: Every other member of its equivalence group, by name; empty if it's no group.
        children: How many immediate children it has.
        descendants: How many distinct descendants it has.
    """

    model_config = ConfigDict(frozen=True)

    iri: str
    name: str
    href: str | None
    equivalents: list[EntityLink]
    children: int
    descendants: int


class Parents(BaseModel):
    """An entity's direct parents in a hierarchy.

    Attributes:
        iri: The entity's IRI.
        hierarchy: The hierarchy's slug.
        parents: The parents, by name.
        more: Whether it has more than `browl.hierarchy.MAX_ANCESTORS`, left out.
    """

    model_config = ConfigDict(frozen=True)

    iri: str
    hierarchy: str
    parents: list[HierarchyNode]
    more: bool = False


class UsageGroup(BaseModel):
    """A subject's usages of the entity, from its Usage tab, or those with no single subject: a page's item.

    Attributes:
        subject: The entity whose axioms they are, or an IRI that's no entity's; None for those with no single subject.
        usages: How many usages the subject has in all. Its axioms are those of its first
            `browl.usage_tab.PAGE_USAGES` (50), so they may be fewer. None for axioms no subject on the page claims,
            which none should be.
        axioms: The axioms, whole, by kind and text.
    """

    model_config = ConfigDict(frozen=True)

    subject: EntityLink | None
    usages: int | None
    axioms: list[AnyAxiom]


class UsagePage(Page[UsageGroup]):
    """A page of an entity's Usage tab, by subject: `page_size` and `total` count subjects, as `items` holds them.

    The usages with no single subject count as one subject. Rarely, a page ends with a group of axioms no subject on it
    claims, which `page_size` doesn't count.

    Attributes:
        usages: How many usages the entity has in all, as its Usage tab's label counts them; some may not be listed.
        annotations_left_out: Why the axioms are without their annotations, if they are; else None.
    """

    usages: int
    annotations_left_out: LeftOut | None = None


class Individual(BaseModel):
    """A named individual, in a class's Individuals tab or the list of them all.

    Attributes:
        iri: Its IRI.
        name: Its name.
        href: Its page's root-relative link.
        types: Its first `browl.individuals.MAX_MEMBER_TYPES` types by name, but the class whose tab it's on.
        more_types: How many more types it has.
    """

    model_config = ConfigDict(frozen=True)

    iri: str
    name: str
    href: str | None
    types: list[EntityLink]
    more_types: int


class IndividualTypes(BaseModel):
    """An individual's direct named types, as its hierarchy column reads them.

    Attributes:
        iri: The individual's IRI.
        types: Its types, by IRI, at most `browl.hierarchy.MAX_ANCESTORS`.
        more: Whether it may have more, left out.
    """

    model_config = ConfigDict(frozen=True)

    iri: str
    types: list[EntityLink]
    more: bool = False


class PropertyRef(BaseModel):
    """A property a search matched through.

    Attributes:
        iri: Its IRI.
        name: Its label, as the web search shows it, e.g. "label" or "exact synonym".
    """

    model_config = ConfigDict(frozen=True)

    iri: str
    name: str


class SearchResult(BaseModel):
    """An entity a search found, with its best-matching value.

    Attributes:
        iri: Its IRI; a punned IRI is one result.
        name: Its name.
        href: Its page's root-relative link.
        types: Its types that the query's `type=` allows.
        value: The value matched, as written.
        language: The value's language tag; None if it has none.
        property: The property the value is asserted with.
        exact: Whether the value is the whole query, once normalized, rather than a prefix match.
    """

    model_config = ConfigDict(frozen=True)

    iri: str
    name: str
    href: str | None
    types: list[EntityType]
    value: str
    language: str | None
    property: PropertyRef
    exact: bool


class CommonMatch(BaseModel):
    """A common value that matches the query: on too many entities to list, so counted, not listed (DESIGN.md §2.6).

    A name-like value on more than 10% of the ontology's entities, and on at least 1,000 of them
    (`browl.search.COMMON_SHARE`, `COMMON_MIN`), tells no entities apart, so search doesn't index it entity by entity:
    NCBITaxon's `GC_ID:1` database cross-reference, on 2.3 M classes, is one. A query matches it as it matches other
    values, with the same `match=`, `type=`, `property=` and `values=`, and gets it here, with counts, rather than as
    results: none of `items` is there for it, and `total` doesn't count it. Most ontologies have none.

    Attributes:
        value: The value, as written.
        property: The property it's asserted with.
        type_counts: How many entities of each type have it, among the types `type=` allows, e.g. `{"class": 2291619}`.
        exact: Whether it's the whole query, once normalized, rather than a prefix match.
    """

    model_config = ConfigDict(frozen=True)

    value: str
    property: PropertyRef
    type_counts: dict[EntityType, int]
    exact: bool


class SearchPage(Page[SearchResult]):
    """A page of search results, best first; `total` counts at most `browl.search.MAX_COUNT`.

    Attributes:
        common: The common values that match (`CommonMatch`), best first: on the first page only, and empty on later
            ones; they aren't among `items`, nor counted in `total`.
    """

    common: list[CommonMatch] = []


def _annotation_iris(annotations: Iterable[owl.Annotation]) -> list[str]:
    return [iri for annotation in annotations for iri in annotation.iris()]


def _model(axiom: owl.Axiom | None, **fields: Any) -> Axiom:
    """Return an axiom's model, or an implied equivalent class's for None."""
    if axiom is None:
        return AXIOM_MODELS[owl.NodeType.EQUIVALENT_CLASSES](implied=True, **fields)
    if isinstance(axiom, owl.OtherAxiom):
        return AXIOM_MODELS[_OTHER](axiom_type=axiom.axiom_type, **fields)  # type: ignore[call-arg]  # its own field
    return AXIOM_MODELS[axiom.type](**fields)


def line_axiom(line: FrameLine, links: Mapping[str, EntityLink]) -> Axiom:
    """Return a frame's line as an axiom: its text as the section shows it."""
    tokens = line.manchester_tokens()
    iris = [token.iri for token in tokens if token.iri is not None] + _annotation_iris(line.annotations)
    return _model(
        line.axiom,
        text=owl.manchester_text(tokens),
        entities=entity_refs(iris, links),
        annotations=axiom_annotations(line.annotations),
    )


def whole_axiom(axiom: owl.Axiom, links: Mapping[str, EntityLink]) -> Axiom:
    """Return an axiom, whole, as the Usage tab shows it."""
    return _model(
        axiom,
        text=axiom.manchester,
        entities=entity_refs(axiom.iris(), links),
        annotations=axiom_annotations(axiom.annotations),
    )


def _link(iri: str, links: Mapping[str, EntityLink]) -> EntityLink:
    return links.get(iri) or no_link(iri)


def axiom_sections(groups: Iterable[AxiomGroup], links: Mapping[str, EntityLink]) -> list[AxiomSection]:
    """Return a frame's sections (`browl.frames.frame_groups`), each line as an axiom."""
    return [
        AxiomSection(
            section=api_value(Section, group.section),
            label=group.label,
            entity_kind=None if group.kind is None else api_value(EntityKind, group.kind),
            property=None if group.property is None else _link(group.property.iri, links),
            axioms=[line_axiom(line, links) for line in group.lines],
        )
        for group in groups
    ]


def hierarchy_node(node: TreeNode) -> HierarchyNode:
    """Return a hierarchy node as the API gives it."""
    return HierarchyNode(
        iri=node.link.iri,
        name=node.link.name,
        href=node.link.href,
        equivalents=node.equivalents,
        children=node.children,
        descendants=node.descendants,
    )


def linked(iris: Iterable[str], links: Mapping[str, EntityLink]) -> list[EntityLink]:
    """Return IRIs' links, an IRI without a page as text (`browl.links.no_link`)."""
    return [_link(iri, links) for iri in iris]
