"""The OWLAPI in a render worker's JVM, reached through JPype (DESIGN.md §2.1).

Only render workers (`browl.render_worker`) start a JVM, each on its main thread, which then makes every Java call; the
web process starts none (P-35). Java objects stay inside this module and the other bridge modules, which give the
functions that wrap them Python types.
"""

import functools
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import jpype

logger = logging.getLogger(__name__)

FRAGMENT_IRI = "urn:browl:fragment"
"""Document IRI of each fragment ontology; fragments have no IRI of their own."""


class FragmentError(Exception):
    """The OWLAPI couldn't parse a fragment."""


@dataclass(frozen=True, slots=True)
class _Java:
    """The Java classes the bridge uses, and the immutable Java objects every parse shares."""

    ByteArrayInputStream: Any
    NTriplesDocumentFormat: Any
    OWLManager: Any
    OWLOntologyCreationException: Any
    StreamDocumentSource: Any
    fragment_iri: Any
    loader_configuration: Any


@functools.cache  # not `browl.caches`: only child processes with a JVM fill it, so the app's report would show it empty
def _java() -> _Java:
    """Look the classes up once, on first use; the JVM must be running."""
    configuration = jpype.JClass("org.semanticweb.owlapi.model.OWLOntologyLoaderConfiguration")()
    missing_imports = jpype.JClass("org.semanticweb.owlapi.model.MissingImportHandlingStrategy")
    return _Java(
        ByteArrayInputStream=jpype.JClass("java.io.ByteArrayInputStream"),
        NTriplesDocumentFormat=jpype.JClass("org.semanticweb.owlapi.formats.NTriplesDocumentFormat"),
        OWLManager=jpype.JClass("org.semanticweb.owlapi.apibinding.OWLManager"),
        OWLOntologyCreationException=jpype.JClass("org.semanticweb.owlapi.model.OWLOntologyCreationException"),
        StreamDocumentSource=jpype.JClass("org.semanticweb.owlapi.io.StreamDocumentSource"),
        fragment_iri=jpype.JClass("org.semanticweb.owlapi.model.IRI").create(FRAGMENT_IRI),
        # Loader configurations are immutable: each setter returns a new one.
        loader_configuration=configuration.setMissingImportHandlingStrategy(missing_imports.SILENT),
    )


@jpype.JImplements("org.semanticweb.owlapi.model.OWLOntologyFactory", deferred=True)
class _OnlyDocumentFactory:
    """An ontology factory that loads one document source, through another factory, and refuses to load any other.

    A pattern match on the N-Triples can't find every import to ignore (an IRI can be written with escapes), so imports
    are refused where they're loaded instead.
    """

    def __init__(self, factory: Any, source: Any) -> None:
        """Load `source`, only, with `factory`."""
        self._factory = factory
        self._source = source

    @jpype.JOverride
    def canLoad(self, source: Any) -> bool:  # noqa: N802
        """Accept every source, to refuse all but one in `loadOWLOntology`.

        A source refused here makes the manager raise an error that the missing-import strategy doesn't cover, so an
        import would fail the whole fragment.
        """
        return True

    @jpype.JOverride
    def canCreateFromDocumentIRI(self, iri: Any) -> bool:  # noqa: N802
        """Pass on: creating an empty ontology reads nothing."""
        return bool(self._factory.canCreateFromDocumentIRI(iri))

    @jpype.JOverride
    def createOWLOntology(self, manager: Any, ontology_id: Any, document_iri: Any, handler: Any) -> Any:  # noqa: N802
        """Pass on: creating an empty ontology reads nothing."""
        return self._factory.createOWLOntology(manager, ontology_id, document_iri, handler)

    @jpype.JOverride
    def loadOWLOntology(self, manager: Any, source: Any, handler: Any, configuration: Any) -> Any:  # noqa: N802
        """Load the one document source, refusing any other (document sources don't override `equals`)."""
        if not source.equals(self._source):
            raise _java().OWLOntologyCreationException(f"browl doesn't load {source.getDocumentIRI()}")
        return self._factory.loadOWLOntology(manager, source, handler, configuration)

    @jpype.JOverride
    def setLock(self, lock: Any) -> None:  # noqa: N802
        """Pass the manager's lock on; JPype's proxies can't call this default method themselves."""
        self._factory.setLock(lock)


@contextmanager
def ntriples_ontology(ntriples: bytes) -> Iterator[Any]:
    """Parse N-Triples as a fresh OWLAPI ontology, removed from its manager on leaving the block.

    Imports aren't followed: a fragment's `owl:imports` axioms are kept, but
    nothing is fetched. The manager's only ontology factory refuses to load any document but the fragment, so each
    import fails to load, silently, without the OWLAPI ever opening its IRI.

    Yields:
        The `OWLOntology`.

    Raises:
        FragmentError: The OWLAPI couldn't parse the N-Triples.
    """
    java = _java()
    source = java.StreamDocumentSource(
        java.ByteArrayInputStream(ntriples), java.fragment_iri, java.NTriplesDocumentFormat(), "application/n-triples"
    )
    manager = java.OWLManager.createOWLOntologyManager()
    factories = manager.getOntologyFactories()
    [factory] = factories  # OWLManager's one factory, which loads documents from any source, including IRIs
    factories.set(_OnlyDocumentFactory(factory, source))
    try:
        ontology = manager.loadOntologyFromOntologyDocument(source, java.loader_configuration)
    except java.OWLOntologyCreationException as error:
        raise FragmentError(f"the OWLAPI couldn't parse the fragment: {error}") from error
    try:
        yield ontology
    finally:
        manager.removeOntology(ontology)
