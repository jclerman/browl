"""Tests for the entity lists (P-60) that the app's hooks fill, and the datatypes in them, from a real Fuseki."""

from contextlib import closing
from pathlib import Path

import httpx2
import pytest

from browl.entity_lists import EntityList, read_list_page
from browl.enums import Reasoner
from browl.jobs import JobContext
from browl.loading import dataset_name
from browl.precache.stage import pre_cache
from tests.helpers import connect, make_settings, new_dataset

pytestmark = pytest.mark.anyio

EX = "http://example.org/l#"
ONTOLOGY = f"""@prefix : <{EX}> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
<http://example.org/l> a owl:Ontology ; rdfs:label "aaa" .
:B a owl:Class ; rdfs:label "beta" .
:A a owl:Class ; rdfs:label "Beta" .
:pun a owl:Class , owl:NamedIndividual , rdfs:Datatype ; rdfs:label "Pun" .
:age a rdfs:Datatype ; rdfs:label "wrong"@fr , "age in years"@en ; owl:deprecated true .
:unnamed a rdfs:Datatype .
[] a rdfs:Datatype ; owl:onDatatype xsd:integer ; owl:withRestrictions () .
"""
"""Classes whose names tie but for case; an IRI that's a class, an individual and a datatype; two datatypes, one named
and deprecated; and an anonymous data range."""


async def test_lists_on_real_fuseki(fuseki_url: str, data_dir: Path) -> None:
    """Check the declared datatypes' rows, and each listed IRI's place, kinds and count; the ontology isn't listed.

    The hooks are the app's own (`browl.precache.stage.HOOKS`), so this also checks that `lists` is among them, after
    those that name and mark entities.
    """
    settings = make_settings({"LANGUAGE_RANKING": ["en", "fr"], "EXTRA_PREFIXES": {"l": EX}})
    async with httpx2.AsyncClient(base_url=fuseki_url, timeout=60) as http:
        generation = await new_dataset(http)
        name = dataset_name(generation)
        try:
            headers = {"Content-Type": "text/turtle"}
            (await http.post(f"/{name}/data", content=ONTOLOGY.encode(), headers=headers)).raise_for_status()
            await pre_cache(JobContext(generation, settings, Reasoner.NONE), http)
        finally:
            await http.delete(f"/$/datasets/{name}")
    with closing(connect(settings, generation)) as connection:
        query = "SELECT iri, display_name, curie, deprecated FROM datatype ORDER BY iri"
        assert connection.execute(query).fetchall() == [
            (f"{EX}age", "age in years", "l:age", 1),
            (f"{EX}pun", "Pun", "l:pun", 0),
            (f"{EX}unnamed", "l:unnamed", "l:unnamed", 0),
        ]
        rows = connection.execute(
            "SELECT i.position, coalesce(e.iri, d.iri), d.id IS NOT NULL FROM list_item AS i"
            " LEFT JOIN entity AS e ON e.id = i.entity LEFT JOIN datatype AS d ON d.id = i.datatype ORDER BY i.position"
        ).fetchall()
        # rdfs:label and owl:deprecated are used, so they're annotation properties, listed by their CURIEs.
        assert [(position, iri.rpartition("#")[2], datatype) for position, iri, datatype in rows] == [
            (1, "age", 1),
            (2, "A", 0),  # "Beta" and "beta" tie, so by IRI
            (3, "B", 0),
            (4, "unnamed", 1),
            (5, "deprecated", 0),
            (6, "pun", 1),
            (7, "label", 0),
        ]
        assert connection.execute("SELECT kinds, deprecated, count FROM list_count").fetchall() == [
            ("AnnotationProperty", 0, 2),
            ("Class", 0, 2),
            ("Class Datatype NamedIndividual", 0, 1),
            ("Datatype", 0, 1),
            ("Datatype", 1, 1),
        ]
        assert connection.execute("SELECT * FROM list_field").fetchall() == [("name", 3)]  # "age in years"
        assert connection.execute("SELECT count(*) FROM entity WHERE type = 'datatype'").fetchone() == (0,)
        found = read_list_page(connection, EntityList(text="years"), 1, 10, settings.reserved_prefix, "")
        assert ([row.name for row in found.entities], found.total) == (["age in years"], 1)
