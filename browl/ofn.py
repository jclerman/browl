"""List an OWL Functional Syntax (OFN) document's imports and convert it to Turtle, in one OWLAPI parse (§2.4).

Only the OWLAPI reads OFN, so it lists the imports: a separate scan could read a crafted file differently and miss one
that the OWLAPI would then load (PR #70's review). Every document load but the file's own is refused, before anything is
opened, so the parse reads no other file and sends no request. The Turtle written keeps the import declarations, except
relative ones, which can't be fetched; it's what the TDB2 loader and ROBOT read: nothing else reads the OFN file.

The parse holds the whole ontology, so it runs in its own process (`python -m browl.ofn`), with its own heap limit and
time limit, like ROBOT's, never in the app's JVM.
"""

import asyncio
import json
import sys
from dataclasses import dataclass
from pathlib import Path

from browl.compressed import is_gzipped, open_file
from browl.jobtypes import StageError
from browl.outbox import clean_up, move_output, outbox_path
from browl.process import NO_NETWORK_JAVA_OPTIONS, run_process
from browl.robot import jvm_limit_reason
from browl.settings import Settings
from browl.tasks import to_thread_shielded

OUT_OF_MEMORY = "OutOfMemoryError"


@dataclass(frozen=True)
class InvalidIRIs:
    """A document's IRIs that aren't valid (`browl.iris.is_iri`), as the imports stage finds them (DESIGN.md §2.4).

    Attributes:
        examples: Those found, up to `browl.imports.MAX_INVALID_COUNTED`, unescaped, each once, cut to one more
            character than an error quotes.
        count: How many distinct ones were found, counted up to one more than `browl.imports.MAX_INVALID_COUNTED`.
        unchecked: Why part of the document couldn't be checked, e.g. an IRI too long to hold; None if all of it was.
    """

    examples: tuple[str, ...] = ()
    count: int = 0
    unchecked: str | None = None


@dataclass(frozen=True)
class FoundTags:
    """Some of a document's language tags, as the imports stage finds them (DESIGN.md §2.4, "Language tags").

    Attributes:
        examples: The tags, each once, as Jena writes them, up to `browl.imports.MAX_INVALID_COUNTED`; a long one is
            cut to one more character than an error quotes.
        count: How many distinct ones were found: of unsupported tags, counted up to one more than
            `browl.imports.MAX_INVALID_COUNTED`; of unregistered ones, among the first `browl.imports.MAX_TAGS_KEPT`
            tags the document holds.
    """

    examples: tuple[str, ...]
    count: int


@dataclass(frozen=True)
class Listing:
    """What a document says about imports, as the parser that reads it next reads it.

    Attributes:
        imports: The IRIs it imports, each once.
        names: IRIs it's known by, which an import of it may name: an OFN document's ontology and version IRIs; an RDF
            document's ontologies that import something.
        triples: How many triples it holds, if the parser counted them, as `riot` does; else None.
        declared: The IRIs it declares annotation properties, as written, before any reasoning or conversion adds
            declarations (`browl.jobs.JobContext.declared_annotation_properties`); None if there are more than
            `MAX_DECLARED`.
        invalid_iris: The invalid IRIs it holds, if any, or part it couldn't check; None if it holds none, or wasn't
            checked.
        unsupported_tags: The language tags it holds that browl doesn't accept, counted as invalid IRIs are; None if it
            holds none, or wasn't checked.
        unregistered_tags: Those it accepts, but whose language isn't registered; None likewise.
    """

    imports: list[str]
    names: frozenset[str] = frozenset()
    triples: int | None = None
    declared: frozenset[str] | None = frozenset()
    invalid_iris: InvalidIRIs | None = None
    unsupported_tags: FoundTags | None = None
    unregistered_tags: FoundTags | None = None


MAX_DECLARED = 10_000
"""The most annotation-property declarations recorded for one load's files: more, and the store's declarations decide
which are undeclared, as a reasoning run declares every entity (`browl.precache.entities`)."""


async def convert_ofn(source: Path, output: Path, settings: Settings) -> Listing:
    """Convert an OFN document to Turtle at `output`, returning its imports; failed or stopped, it leaves nothing there.

    Runs within the reasoner limits (`REASONER_TIMEOUT_S`, `REASONER_MAX_HEAP`), as ROBOT's conversion did, and in the
    sandbox, if there is one (`SANDBOX_SOCKET`). The Turtle and the imports' listing are written to the outbox, then
    moved beside `output` and checked there (`browl.outbox.move_output`) before the listing is read. The outbox is
    emptied after, so nothing is left there (one job runs at a time).

    Raises:
        StageError: The OWLAPI couldn't read it, a limit was hit, or an output isn't a regular file with one link.
    """
    listed = output.with_name(f"{output.stem}.imports.json")
    partial = await asyncio.to_thread(outbox_path, settings.data_dir, output)
    listed_partial = await asyncio.to_thread(outbox_path, settings.data_dir, listed)
    command = [
        sys.executable,
        "-m",
        "browl.ofn",
        str(settings.robot_jar),
        settings.reasoner_max_heap,
        str(source),
        str(partial),
        str(listed_partial),
    ]
    try:
        completed = await run_process(
            command,
            timeout_s=settings.reasoner_timeout_s,
            watch=[output.parent],
            name="OFN conversion",
            sandbox=settings.sandbox_socket,
        )
        reason = jvm_limit_reason(
            completed,
            "the OFN conversion",
            timeout=f"REASONER_TIMEOUT_S ({settings.reasoner_timeout_s} s)",
            heap=f"REASONER_MAX_HEAP ({settings.reasoner_max_heap})",
            out_of_memory=any(OUT_OF_MEMORY in line for line in completed.tail),
        )
        if reason is not None:
            raise StageError(reason)
        if not completed.ok:
            raise StageError(f"parse error: the OWLAPI couldn't read it as OWL Functional Syntax:\n{completed.output}")
        # Shielded: a cancel waits for the move, so the cleanup can't run before it.
        await to_thread_shielded(move_output, partial, output)
        await to_thread_shielded(move_output, listed_partial, listed)
        found = json.loads(await asyncio.to_thread(_read, listed))
        await to_thread_shielded(clean_up, settings.data_dir, listed)
    except BaseException:
        await to_thread_shielded(clean_up, settings.data_dir, output, listed)
        raise
    declared = found["declared"]
    return Listing(
        found["imports"], frozenset(found["names"]), declared=None if declared is None else frozenset(declared)
    )


def _read(path: Path) -> bytes:
    """Read a job's file, refusing a symlink (`browl.compressed.open_file`)."""
    with open_file(path) as file:
        return file.read()


def _main(robot_jar: str, max_heap: str, source: str, output: str, listed: str) -> int:
    """Parse `source`, refusing every other document, save it as Turtle at `output`, and its imports at `listed`.

    The imports, and the ontology's IRI and version IRI, are written to a file, as JSON, since the OWLAPI logs to
    standard output.
    """
    import jpype  # only the child process starts a JVM

    from browl.owlapi import _java, _OnlyDocumentFactory

    jpype.startJVM(f"-Xmx{max_heap}", "-XX:+ExitOnOutOfMemoryError", *NO_NETWORK_JAVA_OPTIONS, classpath=[robot_jar])
    java = _java()
    file_class = jpype.JClass("java.io.File")
    file = file_class(source)
    ofn = jpype.JClass("org.semanticweb.owlapi.formats.FunctionalSyntaxDocumentFormat")()
    if is_gzipped(source):  # the OWLAPI decompresses only from a gzip source, unlike ROBOT and Jena
        source_ = jpype.JClass("org.semanticweb.owlapi.io.GZipFileDocumentSource")(
            file, jpype.JClass("org.semanticweb.owlapi.model.IRI").create(file), ofn, None
        )
    else:
        source_ = jpype.JClass("org.semanticweb.owlapi.io.FileDocumentSource")(file, ofn)
    manager = java.OWLManager.createOWLOntologyManager()
    factories = manager.getOntologyFactories()
    [factory] = factories
    factories.set(_OnlyDocumentFactory(factory, source_))
    try:
        ontology = manager.loadOntologyFromOntologyDocument(source_, java.loader_configuration)
    except java.OWLOntologyCreationException as error:
        sys.stderr.write(f"{error.getMessage()}\n")
        return 1
    declarations = list(ontology.getImportsDeclarations())
    for declaration in declarations:
        # A relative import can't be fetched, and the Turtle would resolve it against its base, to an IRI other than
        # the one listed, which the catalog wouldn't map; so it's left out.
        if not declaration.getIRI().isAbsolute():
            manager.applyChange(jpype.JClass("org.semanticweb.owlapi.model.RemoveImport")(ontology, declaration))
    turtle = jpype.JClass("org.semanticweb.owlapi.formats.TurtleDocumentFormat")()
    parsed = manager.getOntologyFormat(ontology)
    if parsed is not None and parsed.isPrefixOWLOntologyFormat():
        turtle.copyPrefixesFrom(parsed.asPrefixOWLOntologyFormat())
    target = jpype.JClass("org.semanticweb.owlapi.io.FileDocumentTarget")(file_class(output))
    manager.saveOntology(ontology, turtle, target)
    ontology_id = ontology.getOntologyID()
    names = [str(iri.get()) for iri in (ontology_id.getOntologyIRI(), ontology_id.getVersionIRI()) if iri.isPresent()]
    annotation = jpype.JClass("org.semanticweb.owlapi.model.EntityType").ANNOTATION_PROPERTY
    declared = [
        str(axiom.getEntity().getIRI())
        for axiom in ontology.getAxioms(jpype.JClass("org.semanticweb.owlapi.model.AxiomType").DECLARATION)
        if axiom.getEntity().getEntityType() == annotation
    ]
    found = {
        "imports": [str(declaration.getIRI()) for declaration in declarations],
        "names": names,
        "declared": declared if len(declared) <= MAX_DECLARED else None,
    }
    Path(listed).write_text(json.dumps(found), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(_main(*sys.argv[1:]))
