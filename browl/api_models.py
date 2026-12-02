"""The JSON API's response models (DESIGN.md §2.13, JSON API), and their conversion from the pages' data.

The pages' own models (`browl.overview`, `browl.hierarchy`, `browl.usage_tab`, `browl.individuals`, `browl.search`)
hold what each panel shows; these give the same data in a stable shape. An axiom is a model of its own kind
(`AXIOM_MODELS`), each a subclass of `Axiom`, served as `AnyAxiom`, a union discriminated by `kind`, so the OpenAPI
schema documents every kind.
"""

import functools
import operator
import typing
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, create_model

from browl import owl
from browl.annotations import AnnotationGroup
from browl.axioms import LeftOut
from browl.derived import EntityType
from browl.frames import AxiomGroup, FrameLine, Section
from browl.hierarchy import TreeNode
from browl.links import EntityLink, no_link
from browl.overview import shown_name

API_TITLE = "browl JSON API"
"""The title of the API's OpenAPI schema and docs page."""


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
    """An entity's annotations panel.

    Attributes:
        iri: The entity's IRI.
        groups: Its annotations, by property, each value with its axiom annotations, as the panel orders them; None if
            they couldn't be read, or are too many to show.
        too_many: Whether they're too many to show (`browl.annotations.MAX_ANNOTATIONS`).
        annotations_left_out: Why the values are without their axiom annotations, if they are; else None.
        links: Each IRI they mention, properties included, with its name and page.
    """

    model_config = ConfigDict(frozen=True)

    iri: str
    groups: list[AnnotationGroup] | None
    too_many: bool = False
    annotations_left_out: LeftOut | None = None
    links: dict[str, EntityLink]


class Axiom(BaseModel):
    """An axiom, as a panel shows it; each kind is a subclass (`AXIOM_MODELS`), told apart by `kind`.

    Attributes:
        kind: Its kind, by its OWL 2 functional-syntax name (`SubClassOf`), or `OtherAxiom`.
        text: It in Manchester syntax, every entity a full IRI (`<…>`), as the panel shows it: in a frame's section,
            the part after the section's keyword (a superclass's expression under SubClass Of); in the Usage tab, whole.
        names: The name shown for each IRI it and its annotations mention, by IRI.
        annotations: Its annotations, nested ones within (DESIGN.md §2.8, Axiom annotations).
        implied: Whether it's an equivalent class that no axiom states, only the class's equivalence group implies.
    """

    model_config = ConfigDict(frozen=True)

    kind: str
    text: str
    names: dict[str, str]
    annotations: tuple[owl.Annotation, ...] = ()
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
        entity_kind: The kind of entity it's for; None for Other axioms. A punned IRI has sections for each kind.
        property: For an individual's property assertions, the property whose values its axioms give; else None.
        axioms: Its axioms, in the order shown.
    """

    model_config = ConfigDict(frozen=True)

    section: Section
    label: str
    entity_kind: owl.EntityKind | None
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
    """A subject's usages of the entity on a page of its Usage tab, or those with no single subject.

    Attributes:
        subject: The entity whose axioms they are; None for those with no single subject.
        continued: Whether the subject's usages started on an earlier page.
        axioms: The axioms, whole, by kind and text.
    """

    model_config = ConfigDict(frozen=True)

    subject: EntityLink | None
    continued: bool = False
    axioms: list[AnyAxiom]


class UsagePage(Page[UsageGroup]):
    """A page of an entity's Usage tab: `page_size` and `total` count usages; `items` holds them by subject.

    Attributes:
        annotations_left_out: Why the axioms are without their annotations, if they are; else None.
    """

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
    """A value that matches, on too many entities to list them, so only counted (DESIGN.md §2.6, Common values).

    Attributes:
        value: The value, as written.
        property: The property it's asserted with.
        entities: How many entities of each type have it.
        exact: Whether it's the whole query, rather than a prefix match.
    """

    model_config = ConfigDict(frozen=True)

    value: str
    property: PropertyRef
    entities: dict[EntityType, int]
    exact: bool


class SearchPage(Page[SearchResult]):
    """A page of search results, best first; `total` counts at most `browl.search.MAX_COUNT`.

    Attributes:
        common: The common values that match, best first: on the first page only.
    """

    common: list[CommonMatch] = []


def _names(iris: Iterable[str], links: Mapping[str, EntityLink]) -> dict[str, str]:
    return {iri: shown_name(iri, links) for iri in iris}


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
        names=_names(iris, links),
        annotations=line.annotations,
    )


def whole_axiom(axiom: owl.Axiom, links: Mapping[str, EntityLink]) -> Axiom:
    """Return an axiom, whole, as the Usage tab shows it."""
    return _model(axiom, text=axiom.manchester, names=_names(axiom.iris(), links), annotations=axiom.annotations)


def _link(iri: str, links: Mapping[str, EntityLink]) -> EntityLink:
    return links.get(iri) or no_link(iri)


def axiom_sections(groups: Iterable[AxiomGroup], links: Mapping[str, EntityLink]) -> list[AxiomSection]:
    """Return a frame's sections (`browl.frames.frame_groups`), each line as an axiom."""
    return [
        AxiomSection(
            section=group.section,
            label=group.label,
            entity_kind=group.kind,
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
