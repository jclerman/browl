"""The enums that more than one browl module uses, apart from the API's (`browl.api_models`).

It imports only the standard library, so a module needing just an enum doesn't load its main user's dependencies
(`tests/test_enums.py`). `browl.derived` imports it, so editing any enum here, but not a docstring, makes the derived
database out of date, so pre-caching runs again (DESIGN.md §2.5, Build keys). An enum the API's schema shows is
described there by its docstring, so write that for the API's users, or annotate the field with
`browl.documented.Described`.
"""

from enum import IntEnum, StrEnum


class Role(StrEnum):
    """What a signed-in account may do on the site, as `account.role` stores it (DESIGN.md §2.11).

    An account with no role may do what anyone may; an admin may do all a user may.

    Attributes:
        USER: Use the API's read-only routes, and manage its own API tokens: the "API user" of DESIGN.md §1.1.
        ADMIN: Everything.
    """

    USER = "user"
    ADMIN = "admin"


class TokenType(StrEnum):
    """What an API token lets a request do at most, as `api_token.type` stores it; its owner's role limits it too.

    Attributes:
        READ_ONLY: Use the API's read-only routes, as a user may.
        READ_WRITE: Use its admin routes too. Only an admin may own one.
    """

    READ_ONLY = "read-only"
    READ_WRITE = "read-write"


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


class Work(StrEnum):
    """What a job runner holds the job lock for (`browl.jobs.JobRunner`).

    All but `JOB` come after the job's end is shown, while no upload can start yet; their values are how the admin
    pages and a refused upload's reason name them.
    """

    JOB = "running a load"
    REMOVING_PREVIOUS = "removing the previous ontology"
    REMOVING_FAILED = "removing what the failed load left"
    REMOVING_CANCELLED = "removing what the canceled load left"
    FINISHING = "finishing the last load"


class Cancellable(StrEnum):
    """What an admin can cancel: the running load or rebuild, or the build of the served load's usage table (A-10)."""

    LOAD = "load"
    REBUILD = "rebuild"
    USAGE_TABLE = "usage-table"


class EntityKind(StrEnum):
    """An entity's kind, by its OWL 2 name."""

    CLASS = "Class"
    DATATYPE = "Datatype"
    OBJECT_PROPERTY = "ObjectProperty"
    DATA_PROPERTY = "DataProperty"
    ANNOTATION_PROPERTY = "AnnotationProperty"
    NAMED_INDIVIDUAL = "NamedIndividual"


def kind_of(type_: str) -> EntityKind:
    """Return the kind of an entity of a type (`EntityType`), as stored; the ontology's has none.

    Examples:
        >>> kind_of("data_property")
        <EntityKind.DATA_PROPERTY: 'DataProperty'>
    """
    return EntityKind[EntityType(type_).name]


class AxiomTokenKind(StrEnum):
    """What a token of an axiom's rendered Manchester syntax is (`browl.owl`).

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


class MentionMatchedBy(StrEnum):
    """How a text mentions an entity (§3, Entity mentions in prose).

    Attributes:
        NAME: By a name-like value.
        CURIE: By the entity's CURIE (`entity.curie`), exactly.
        ID: By another ID of its own (`browl.mentions`): the end of its IRI, e.g. `HP_0001250`, or a value of an ID
            property; or by any of its IDs written otherwise, such as in another case.
        IRI: By the entity's IRI, exactly.
    """

    NAME = "name"
    CURIE = "curie"
    ID = "id"
    IRI = "iri"


class NameConfidence(StrEnum):
    """How far a name that a text has can be taken to mean the entity it's on (§3, Entity mentions in prose).

    Attributes:
        EXACT: Its property gives names of the entity itself.
        LOW: Its property is one of `LOW_CONFIDENCE_NAME_PROPERTIES`, or under one: it often names something else.
    """

    EXACT = "exact"
    LOW = "low"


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
    """A usage's subject's group, in the tab's order (`browl.usage_tab.sorted_usages`).

    Attributes:
        NAMED: An entity's IRI.
        NO_SUBJECT: None: a root with no owner.
        NOT_ENTITY: An IRI that's no entity's.
    """

    NAMED = 0
    NO_SUBJECT = 1
    NOT_ENTITY = 2


class ReadFailure(StrEnum):
    """Why a read of the ontology failed (`browl.api_reads.ReadError`), so that a caller can say what to do.

    Attributes:
        OTHER: Another reason, which the error's detail says.
        UNKNOWN_IRI: No entity has the IRI.
        PAST_LAST_PAGE: The page is past the last.
        NO_HIERARCHY: The entity is in no hierarchy.
        NOT_A_CLASS: The entity isn't a class.
        USAGES_TOO_LARGE: A page's usages are too large to give.
        TEXT_TOO_LONG: The text is longer than the site accepts.
    """

    OTHER = "other"
    UNKNOWN_IRI = "unknown_iri"
    PAST_LAST_PAGE = "past_last_page"
    NO_HIERARCHY = "no_hierarchy"
    NOT_A_CLASS = "not_a_class"
    USAGES_TOO_LARGE = "usages_too_large"
    TEXT_TOO_LONG = "text_too_long"
