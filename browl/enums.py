"""The enums that more than one browl module uses, apart from the API's (`browl.api_models`).

It imports only the standard library, so that a module needing just an enum, such as the `browl` command
(`browl.cli`), doesn't load the dependencies of the module that uses the enum most (`tests/test_enums.py`). An enum one
module alone uses stays in it, and enums that mix in `browl.documented.Documented`, such as the API's own in
`browl.api_models`, stay out, as it needs pydantic. An enum here that the API's schema shows is described by its
docstring, which pydantic uses as it is, so that docstring is written for the API's users; where it can't be, the field
is annotated with `browl.documented.Described` instead.

`browl.derived` imports it, so it's in every pre-caching component's build key: editing any enum here makes the derived
database out of date (DESIGN.md §2.5, Build keys).
"""

from enum import IntEnum, StrEnum


class Reasoner(StrEnum):
    """The reasoner an admin chooses for a load job; `none` skips the reasoning stage."""

    NONE = "none"
    ELK = "elk"
    HERMIT = "hermit"


class EntityType(StrEnum):
    """An entity's type, as `entity.type` stores it.

    Declared in the navigation bar's order, as `browl.enums.EntityKind` is, in which pages list an IRI's types.
    """

    ONTOLOGY = "ontology"
    CLASS = "class"
    OBJECT_PROPERTY = "object_property"
    DATA_PROPERTY = "data_property"
    ANNOTATION_PROPERTY = "annotation_property"
    NAMED_INDIVIDUAL = "named_individual"


class AxiomCountKind(StrEnum):
    """A kind of axiom the home page counts, as `axiom_count.kind` stores it (`browl.precache.axiom_counts`).

    Attributes:
        LOGICAL: A logical axiom: a class, property or individual axiom, a key, or a SWRL rule.
        DECLARATION: A declaration.
        ANNOTATION: An annotation assertion, or an annotation property's sub-property, domain or range.
        DATATYPE_DEFINITION: A datatype definition.
    """

    LOGICAL = "logical"
    DECLARATION = "declaration"
    ANNOTATION = "annotation"
    DATATYPE_DEFINITION = "datatype_definition"


class UsageRootKind(StrEnum):
    """What a root of the blank-node owner map is, as `usage_root.kind` stores it (DESIGN.md §2.5).

    Attributes:
        TRIPLE: A triple with an IRI subject, its owner, and a blank object (`owner predicate _:label`).
        AXIOM: A reified axiom (`_:label a owl:Axiom`), owned by its `owl:annotatedSource` if that's an IRI.
        GENERAL: A blank node nothing links to, with no owner: a general class axiom, an n-ary axiom, a negative
            property assertion, a SWRL rule.
        ASSERTION: A triple whose subject is an anonymous individual (`_:label predicate object`), with no owner.
    """

    TRIPLE = "triple"
    AXIOM = "axiom"
    GENERAL = "general"
    ASSERTION = "assertion"


class AnnotationsLeftOut(StrEnum):
    """Why a panel's axiom annotations are left out, which the page says: too many, or they couldn't be read."""

    TOO_MANY = "too_many"
    FAILED = "failed"


class JobStage(StrEnum):
    """The stages of a load job, in the order they run."""

    UPLOADING = "uploading"
    IMPORTS = "imports"
    REASONING = "reasoning"
    LOADING = "loading"
    PRE_CACHING = "pre-caching"
    READY = "ready"


class SiteState(StrEnum):
    """What the site serves (U-16): the "loading" page, the "not available" page, or the ontology."""

    LOADING = "loading"
    NOT_AVAILABLE = "not available"
    AVAILABLE = "available"


class EntityKind(StrEnum):
    """An entity's kind, by its OWL 2 name."""

    CLASS = "Class"
    DATATYPE = "Datatype"
    OBJECT_PROPERTY = "ObjectProperty"
    DATA_PROPERTY = "DataProperty"
    ANNOTATION_PROPERTY = "AnnotationProperty"
    NAMED_INDIVIDUAL = "NamedIndividual"


class AxiomTokenKind(StrEnum):
    """What a token is.

    `KEYWORD` is an axiom's keyword (`SubClassOf`), `CONSTRUCTOR` an expression's (`some`, `and`, `o`); `TEXT` a
    number or a facet; `FUNCTIONAL` an axiom in functional syntax (`OtherAxiom`).
    """

    KEYWORD = "keyword"
    CONSTRUCTOR = "constructor"
    IRI = "iri"
    LITERAL = "literal"
    BLANK_NODE = "blank_node"
    PUNCTUATION = "punctuation"
    TEXT = "text"
    FUNCTIONAL = "functional"


class RenderPanel(StrEnum):
    """A panel whose axioms a worker renders."""

    OVERVIEW = "overview"
    USAGE = "usage"


class SearchMatchedBy(StrEnum):
    """What a search hit matched by (§2.6, CURIEs and IRIs).

    Attributes:
        VALUE: An annotation value.
        CURIE: The entity's CURIE, as the query gives it or as its pages show it (`entity.curie`).
        IRI: The entity's IRI.
    """

    VALUE = "value"
    CURIE = "curie"
    IRI = "iri"


class FileSyntax(StrEnum):
    """What `sniff_syntax` can find a file to be; the first three are the syntaxes accepted (A-2)."""

    TURTLE = "Turtle"
    RDF_XML = "RDF/XML"
    OFN = "OWL Functional Syntax"
    OWL_XML = "OWL/XML"
    COMPRESSED = "compressed"


class UsageSource(StrEnum):
    """Where a usage was found.

    Attributes:
        OBJECT: A triple with the entity as object (`?s ?p <entity>`).
        PREDICATE: A triple with the entity as predicate (`?s <entity> ?o`).
        ROOT: A root of the blank-node owner map that names the entity (`usage_root`).
    """

    OBJECT = "object"
    PREDICATE = "predicate"
    ROOT = "root"


class UsageTableSource(IntEnum):
    """Where a usage was found, as `usage.source` stores it; in the tab's order (`browl.enums.UsageSource`)."""

    OBJECT = 0
    PREDICATE = 1
    ROOT = 2


class UsageSubjectGroup(IntEnum):
    """A usage's subject's group, in the tab's order (`browl.usage_tab.sorted_usages`)."""

    NAMED = 0
    """An entity's IRI."""
    NO_SUBJECT = 1
    """None: a root with no owner."""
    NOT_ENTITY = 2
    """An IRI that's no entity's."""
