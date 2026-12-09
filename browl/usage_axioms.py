"""A Usage tab page's axioms, parsed by the OWLAPI from its fetched fragments, as a typed tree (DESIGN.md §2.8).

The Usage tab (`browl.usage_tab`) fetches a page's usages as fragments (`browl.usage_tab.fetch_usage_fragments`);
`usage_axioms` parses them and converts the axioms into nodes (`browl.owl`), matched to the page's subjects. It's the
parse-and-convert half of the tab, apart from the fetching and the page so that it imports only what parsing needs, as
the Overview's is in `browl.axioms`, whose conversion it shares.
"""

import logging
from collections.abc import Iterable, Mapping
from typing import Any

import jpype

from browl import owl
from browl.axioms import axioms_about, convert_axioms, is_declaration, merged_annotations
from browl.owlapi import FragmentError, check_java_thread, ntriples_ontology
from browl.precache.core import logged_iri

logger = logging.getLogger(__name__)


def usage_axioms(
    subject_triples: bytes,
    general_triples: bytes,
    iri: str,
    subjects: Mapping[str, int],
    annotation_triples: bytes = b"",
    assertion_triples: bytes = b"",
) -> tuple[dict[str, list[owl.AnyAxiom]], list[owl.AnyAxiom]]:
    """Parse a page's fragments (`browl.usage_tab.fetch_usage_fragments`); return its axioms by subject, and the rest.

    An axiom of the first fragment goes to the subject it's about (`browl.axioms.axioms_about`); one about two of the
    page's subjects, such as `DisjointClasses(A, B)`, to the first that has fewer axioms than usages. One about none
    of them can't be one of the page's usages, as OWL's RDF mapping writes an axiom's subject as its main triple's
    (DESIGN.md §2.8), so it's logged and left out. Each keeps its annotations, and gains those
    of the third fragment's axioms that are the same without their annotations. Those are parsed apart, as the OWLAPI
    makes an axiom of a reified one even without its triple, and the query fetches some that aren't the page's: the
    subject's others with a blank object and the same predicate. The anonymous individuals' assertions are parsed apart
    too, and go with those of no subject.

    Call this on the Java thread (`browl.owlapi.run_java`).

    Args:
        subject_triples: The usages with a subject, as N-Triples.
        general_triples: The usages with none; empty if there are none.
        iri: The entity's IRI.
        subjects: The page's subjects, in order, with how many usages each has on the page.
        annotation_triples: The reified axioms that may annotate the first's; empty if there are none.
        assertion_triples: The anonymous individuals' assertions, with the reified axioms on them; empty if there are
            none.

    Raises:
        FragmentError: The OWLAPI couldn't parse a fragment, or failed on it with any other Java exception, or an axiom
            holds an object of a kind no node type covers, or nests too deep.
    """
    check_java_thread()
    found: dict[str, list[Any]] = {subject: [] for subject in subjects}
    unclaimed: list[Any] = []
    general: list[Any] = []
    extra: dict[Any, list[Any]] = {}
    try:
        if subjects:
            with ntriples_ontology(subject_triples) as ontology:
                unclaimed = _assign(ontology, subjects, found)
            if annotation_triples:
                with ntriples_ontology(annotation_triples) as ontology:
                    for axiom in ontology.getAxioms():
                        if axiom.isAnnotated():
                            extra.setdefault(axiom.getAxiomWithoutAnnotations(), []).extend(axiom.getAnnotations())
        if general_triples:
            with ntriples_ontology(general_triples) as ontology:
                general = [axiom for axiom in ontology.getAxioms() if _is_usage(axiom)]
        if assertion_triples:
            with ntriples_ontology(assertion_triples) as ontology:
                general += [axiom for axiom in ontology.getAxioms() if _is_usage(axiom)]
        if unclaimed:
            logger.warning(
                "Leaving out %d axioms of a page of the usages of %s, as they're about none of its subjects",
                len(unclaimed),
                logged_iri(iri),
            )
        by_subject = {
            subject: _usage_nodes(merged_annotations(axioms, extra), subject) for subject, axioms in found.items()
        }
        return by_subject, _usage_nodes(general)
    except jpype.JException as error:
        raise FragmentError(f"the OWLAPI failed on a Usage tab's fragment: {error}") from error


def _is_usage(axiom: Any) -> bool:
    """Return whether a fragment's axiom can be a usage: any but a declaration without annotations.

    The declaration types every page fetches (`fetch_usage_fragments`) are such; an annotated declaration is a usage of
    the entity its annotations name.
    """
    return axiom.isAnnotated() or not is_declaration(axiom)


def _assign(ontology: Any, subjects: Mapping[str, int], found: dict[str, list[Any]]) -> list[Any]:
    """Add each axiom that can be a usage (`_is_usage`) to its subject's in `found`; return those about none."""
    claims: dict[Any, list[str]] = {}
    for subject in subjects:
        for axiom in axioms_about(ontology, subject):
            claims.setdefault(axiom, []).append(subject)
    shared, unclaimed = [], []
    for axiom in ontology.getAxioms():
        if not _is_usage(axiom):
            continue
        owners = claims.get(axiom)
        if owners is None:
            unclaimed.append(axiom)
        elif len(owners) == 1:
            found[owners[0]].append(axiom)
        else:
            shared.append((axiom, owners))
    for axiom, owners in shared:
        owner = next((each for each in owners if len(found[each]) < subjects[each]), owners[0])
        found[owner].append(axiom)
    return unclaimed


def _usage_nodes(axioms: Iterable[Any], subject: str | None = None) -> list[owl.AnyAxiom]:
    """Return axioms as nodes, with their annotations.

    With a subject, a symmetric axiom between two is written with the subject first (`browl.owl.Axiom.with_first`), and
    the axioms sorted again by kind and text, as `convert_axioms` sorts them.
    """
    nodes = convert_axioms(axioms)
    if subject is None:
        return nodes
    return sorted((node.with_first(subject) for node in nodes), key=lambda node: (node.kind, node.manchester))
