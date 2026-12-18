"""Tests for the deprecation pre-caching hook (P-39, U-46): `entity.deprecated`, from a real Fuseki."""

import logging
from contextlib import closing
from pathlib import Path

import httpx2
import pytest

from browl.enums import Reasoner
from browl.jobs import JobContext
from browl.jobtypes import ImportResult
from browl.loading import dataset_name
from browl.precache import deprecated as deprecated_module
from browl.precache.core import Hook
from browl.precache.deprecated import deprecated, is_true
from browl.precache.entities import entities
from browl.precache.stage import HOOKS, pre_cache
from browl.rdf import IRI, RDF_LANG_STRING, RDF_PLAIN_LITERAL, XSD, XSD_BOOLEAN, BlankNode, Literal, Term
from tests.helpers import connect, make_settings, new_dataset

pytestmark = pytest.mark.anyio

EX = "http://example.org/d#"
HOOKS_USED: tuple[Hook, ...] = (entities, deprecated)
ONTOLOGY = f"""@prefix : <{EX}> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
<http://example.org/d> a owl:Ontology .
:boolean a owl:Class ; owl:deprecated true .
:one a owl:Class ; owl:deprecated "1"^^xsd:boolean .
:upper a owl:Class ; owl:deprecated "TRUE"^^xsd:boolean .
:plain a owl:Class ; owl:deprecated "true" .
:string a owl:Class ; owl:deprecated "True"^^xsd:string .
:spaced a owl:Class ; owl:deprecated " true "^^xsd:boolean .
:plainLiteral a owl:Class ; owl:deprecated "true"^^rdf:PlainLiteral .
:false a owl:Class ; owl:deprecated false .
:zero a owl:Class ; owl:deprecated "0"^^xsd:boolean .
:yes a owl:Class ; owl:deprecated "yes" .
:tagged a owl:Class ; owl:deprecated "true"@en .
:iri a owl:Class ; owl:deprecated :boolean .
:both a owl:Class ; owl:deprecated false , true .
:pun a owl:Class , owl:ObjectProperty ; owl:deprecated true .
:sub a owl:Class ; rdfs:subClassOf :boolean .
[] a owl:Axiom ; owl:annotatedSource :sub ; owl:annotatedProperty rdfs:subClassOf ; owl:annotatedTarget :boolean ;
  owl:deprecated true .
:loose owl:deprecated true .
:gone owl:deprecated "1"^^xsd:boolean .
:imported owl:deprecated true .
"""
"""Each accepted form of true, and values that aren't; a punned IRI; `sub`, whose only `owl:deprecated` annotates its
subclass axiom; `loose` and `gone`, deprecated but no entities; and `imported`, the import's class, which the
ontology deprecates."""
IMPORTED = f"""<{EX}imported> a <http://www.w3.org/2002/07/owl#Class> .
<{EX}fromImport> a <http://www.w3.org/2002/07/owl#Class> ;
  <http://www.w3.org/2002/07/owl#deprecated> true .
"""
"""An import's class that it deprecates, and one that the ontology deprecates."""


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (Literal("true", XSD_BOOLEAN), True),
        (Literal("1", XSD_BOOLEAN), True),
        (Literal("True", XSD_BOOLEAN), True),
        (Literal(" true\n", XSD_BOOLEAN), True),
        (Literal("\t1 ", XSD_BOOLEAN), True),
        (Literal("true"), True),
        (Literal("TRUE"), True),
        (Literal("true", RDF_PLAIN_LITERAL), True),
        (Literal("True@", RDF_PLAIN_LITERAL), True),
        (Literal("true@en", RDF_PLAIN_LITERAL), False),
        (Literal("true@"), False),
        (Literal(" true"), False),
        (Literal("false", RDF_PLAIN_LITERAL), False),
        (Literal("false", XSD_BOOLEAN), False),
        (Literal("0", XSD_BOOLEAN), False),
        (Literal("1"), False),
        (Literal("yes"), False),
        (Literal("true", RDF_LANG_STRING, "en"), False),
        (Literal("true", f"{XSD}token"), False),
        (Literal("1", f"{XSD}integer"), False),
        (IRI("http://example.org/true"), False),
        (BlankNode("b0"), False),
        (None, False),
    ],
)
def test_is_true(value: Term | None, expected: bool) -> None:
    """Check which values of `owl:deprecated` are true: true or 1 as a boolean, or a plain true, case ignored.

    A boolean's surrounding whitespace is ignored, as XSD collapses it; a string's isn't.
    """
    assert is_true(value) is expected


def test_runs_after_entities() -> None:
    """Check that the hook runs after the entities hook, whose rows it marks."""
    assert HOOKS.index(deprecated) == HOOKS.index(entities) + 1


async def test_deprecated_on_real_fuseki(
    fuseki_url: str, data_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Check `entity.deprecated` from a real store, with the ontology's and its import's annotations.

    Each accepted form of true marks every pun of its IRI; a false value, another string, a tagged string, an IRI, and
    an axiom's annotation don't. An IRI with both a true and a false value is deprecated, as one true assertion says so.
    The IRIs are marked two at a time, and the log counts the entities marked, not the IRIs.
    """
    monkeypatch.setattr(deprecated_module, "BATCH_ROWS", 2)
    caplog.set_level(logging.INFO, logger=deprecated_module.__name__)
    settings = make_settings()
    async with httpx2.AsyncClient(base_url=fuseki_url, timeout=60) as http:
        generation = await new_dataset(http)
        name = dataset_name(generation)
        try:
            for graph, content in ((None, ONTOLOGY), (f"{EX}import", IMPORTED)):
                response = await http.post(
                    f"/{name}/data",
                    params={} if graph is None else {"graph": graph},
                    content=content.encode(),
                    headers={"Content-Type": "text/turtle"},
                )
                response.raise_for_status()
            imports = [ImportResult(f"{EX}import", triples=1)]
            await pre_cache(JobContext(generation, settings, Reasoner.NONE, imports=imports), http, HOOKS_USED)
        finally:
            await http.delete(f"/$/datasets/{name}")
    with closing(connect(settings, generation, HOOKS_USED)) as connection:
        rows = connection.execute("SELECT iri, type, deprecated FROM entity ORDER BY iri, type")
        found = [(iri.removeprefix(EX), kind) for iri, kind, flagged in rows if flagged]
        loose = connection.execute("SELECT count(*) FROM entity WHERE iri = ?", (f"{EX}loose",)).fetchone()[0]
    assert loose == 0
    assert found == [
        ("boolean", "class"),
        ("both", "class"),
        ("fromImport", "class"),
        ("imported", "class"),
        ("one", "class"),
        ("plain", "class"),
        ("plainLiteral", "class"),
        ("pun", "class"),
        ("pun", "object_property"),
        ("spaced", "class"),
        ("string", "class"),
        ("upper", "class"),
    ]
    assert "12 entities are deprecated" in caplog.messages
