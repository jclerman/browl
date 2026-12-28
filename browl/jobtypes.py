"""What load jobs share with the code of their stages: the imports' results, the tags to warn of, and `StageError`.

They're apart from the job runner (`browl.jobs`) so that pre-caching's build keys, which cover the code pre-caching
imports, don't cover the runner (DESIGN.md §2.5, Build keys).
"""

from pydantic import ConfigDict, NonNegativeInt
from pydantic.dataclasses import dataclass as validated_dataclass


# Validated, so a bad value fails where it's made, and the bounds its JSON Schema advertises hold; `extra="forbid"`
# keeps `ImportResult(**stored)` refusing unknown keys, as a stdlib dataclass does.
@validated_dataclass(frozen=True, config=ConfigDict(extra="forbid"))
class ImportResult:
    """An ontology the served ontology imports, directly or not, and whether it was loaded (A-4).

    Attributes:
        iri: Its IRI, as declared in the `owl:imports` that imports it.
        imported_by: The IRI of the import that imports it; None if the upload does.
        reason: Why it was dropped, e.g. "only http and https imports are fetched"; None if it was fetched.
        triples: How many triples its named graph holds, once loaded; None before then, or if it was dropped.
    """

    iri: str
    imported_by: str | None = None
    reason: str | None = None
    triples: NonNegativeInt | None = None

    @property
    def dropped(self) -> bool:
        """Whether it couldn't be fetched, or wasn't allowed, so it isn't part of the served ontology."""
        return self.reason is not None


@validated_dataclass(frozen=True, config=ConfigDict(extra="forbid"))
class UnregisteredTags:
    """A loaded document's language tags whose language isn't registered, which may be mistakes, e.g. `jp` for `ja`.

    Attributes:
        iri: The import's IRI; None for the upload.
        tags: The first few, as Jena writes them.
        count: How many distinct ones it has, among the tags looked up (`browl.imports.MAX_TAGS_KEPT`).
    """

    iri: str | None
    tags: tuple[str, ...]
    count: NonNegativeInt


class StageError(Exception):
    """A stage failed for a reason worth showing to admins as it is (A-6), e.g. "time limit"."""
