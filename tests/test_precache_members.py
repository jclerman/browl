"""Tests for the members pre-caching hook (P-48): the `member` table, from a real Fuseki."""

import uuid
from contextlib import closing
from pathlib import Path

import httpx2
import pytest

from browl.derived import ALL_INDIVIDUALS
from browl.jobs import JobContext
from browl.jobtypes import ImportResult, Reasoner
from browl.loading import dataset_name
from browl.precache.core import Hook
from browl.precache.entities import entities
from browl.precache.members import members
from browl.precache.names import names
from browl.precache.stage import pre_cache
from browl.robot import reasoning_stage
from browl.settings import Settings
from tests.conftest import find_robot_jar
from tests.helpers import connect, make_settings
from tests.test_robot import job

pytestmark = pytest.mark.anyio

EX = "http://example.org/m#"
HOOKS_USED: tuple[Hook, ...] = (entities, names, members)
ONTOLOGY = f"""@prefix : <{EX}> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
<http://example.org/m> a owl:Ontology .
:Animal a owl:Class ; rdfs:label "Animal" .
:Dog a owl:Class ; rdfs:subClassOf :Animal ; rdfs:label "Dog" .
:rex a owl:NamedIndividual , :Dog , :Animal ; rdfs:label "Rex" .
:fido a owl:NamedIndividual , :Dog ; rdfs:label "fido" .
:zed a owl:NamedIndividual ; rdfs:label "Zed" .
:odd a owl:NamedIndividual , [ a owl:Restriction ; owl:onProperty :p ; owl:someValuesFrom :Dog ] .
:typed a :Dog .
[] a :Dog .
[] a owl:NamedIndividual , :Dog .
"""
"""Rex with an asserted indirect type; Zed with none; odd with only a class expression; typed, an individual that isn't
declared; and two anonymous ones, one declared."""
IMPORTED = f"""<{EX}Cat> a <http://www.w3.org/2002/07/owl#Class> .
<{EX}tom> a <http://www.w3.org/2002/07/owl#NamedIndividual> , <{EX}Cat> .
<{EX}fido> a <{EX}Cat> .
"""
"""An import's class and individual, and a type for one of the ontology's individuals."""


async def load(fuseki_url: str, settings: Settings, graphs: dict[str | None, str]) -> int:
    """Pre-cache the members of Turtle by graph (None: the default; others are imports) in a dataset, then drop it.

    Returns:
        The generation of the derived database built.
    """
    generation = 900_000 + uuid.uuid4().int % 100_000
    name = dataset_name(generation)
    async with httpx2.AsyncClient(base_url=fuseki_url, timeout=60) as http:
        (await http.post("/$/datasets", data={"dbName": name, "dbType": "mem"})).raise_for_status()
        try:
            for graph, content in graphs.items():
                response = await http.post(
                    f"/{name}/data",
                    params={} if graph is None else {"graph": graph},
                    content=content.encode(),
                    headers={"Content-Type": "text/turtle"},
                )
                response.raise_for_status()
            imports = [ImportResult(graph, triples=1) for graph in graphs if graph is not None]
            context = JobContext(generation, settings, Reasoner.NONE, imports=imports)
            await pre_cache(context, http, HOOKS_USED)
        finally:
            await http.delete(f"/$/datasets/{name}")
    return generation


async def test_members_on_real_fuseki(fuseki_url: str, data_dir: Path) -> None:
    """Check `member` from a real store: declared individuals' named types, from the ontology and its imports.

    An undeclared or anonymous individual isn't listed, nor is a class expression; an individual with no named type is
    listed under the stand-in alone.
    """
    settings = make_settings()
    generation = await load(fuseki_url, settings, {None: ONTOLOGY, f"{EX}imported": IMPORTED})
    with closing(connect(settings, generation, HOOKS_USED)) as connection:
        rows = connection.execute(
            "SELECT coalesce(c.iri, 'all'), m.position, i.iri, m.type_index, m.type_count"
            " FROM member AS m JOIN entity AS i ON i.id = m.individual"
            " LEFT JOIN entity AS c ON c.id = m.class AND m.class <> ? ORDER BY m.class = ?, c.iri, m.position",
            (ALL_INDIVIDUALS, ALL_INDIVIDUALS),
        ).fetchall()
    local = [(iri.removeprefix(EX), position, member.removeprefix(EX), *rest) for iri, position, member, *rest in rows]
    assert local == [
        ("Animal", 0, "rex", 0, 2),
        ("Cat", 0, "fido", 1, 2),  # Cat has no name: sorts by its IRI, after Dog
        ("Cat", 1, "tom", 0, 1),
        ("Dog", 0, "fido", 0, 2),
        ("Dog", 1, "rex", 1, 2),
        ("all", 0, "fido", None, 2),
        ("all", 1, "odd", None, 0),  # no name: sorts by its IRI, http://…
        ("all", 2, "tom", None, 1),
        ("all", 3, "rex", None, 2),
        ("all", 4, "zed", None, 0),
    ]


INFERRED = f"""@prefix : <{EX}> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
<http://example.org/m> a owl:Ontology .
:p a owl:ObjectProperty .
:Bone a owl:Class .
:Dog a owl:Class ; owl:equivalentClass [ a owl:Restriction ; owl:onProperty :p ; owl:someValuesFrom :Bone ] .
:Puppy a owl:Class ; rdfs:subClassOf :Dog .
:x a owl:NamedIndividual , [ a owl:Restriction ; owl:onProperty :p ; owl:someValuesFrom :Bone ] .
:y a owl:NamedIndividual , :Puppy .
"""
"""x, a Dog only by inference from Dog's definition; y, a Puppy, so a Dog indirectly."""


async def test_inferred_members(java: None, fuseki_url: str, data_dir: Path) -> None:
    """Check that a type ELK infers, which reasoning materializes, makes an individual a member.

    Reasoning materializes only direct types, so an indirect one isn't a membership.
    """
    settings = make_settings(ROBOT_JAR=str(find_robot_jar()))
    upload = data_dir / "uploads" / "1" / "ontology.ttl"
    upload.parent.mkdir(parents=True)
    upload.write_text(INFERRED)
    context = job(settings, Reasoner.ELK, upload)
    await reasoning_stage(context)
    assert context.reasoned is not None
    generation = await load(fuseki_url, settings, {None: context.reasoned.read_text()})
    with closing(connect(settings, generation, HOOKS_USED)) as connection:
        rows = connection.execute(
            "SELECT c.iri, i.iri FROM member AS m JOIN entity AS c ON c.id = m.class"
            " JOIN entity AS i ON i.id = m.individual ORDER BY c.iri, m.position"
        ).fetchall()
    assert [(c.removeprefix(EX), i.removeprefix(EX)) for c, i in rows] == [("Dog", "x"), ("Puppy", "y")]
