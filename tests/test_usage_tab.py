"""Tests for the Usage tab (P-27b): its order, pages, axioms, label and failures, on the test ontology in Fuseki."""

import functools
import html
import math
import re
import sqlite3
from collections import Counter
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path
from typing import Any

import httpx2
import jpype
import pytest
from starlette.requests import Request

import browl.api
import browl.axioms
import browl.fuseki
import browl.lookup
import browl.owlapi
import browl.precache.stage
import browl.render
import browl.usage_tab
import browl.usage_tables
import browl.usages
from browl import nesting, owl, usage_axioms
from browl.axioms import axioms_about, convert_axioms, entity_axioms, fetch_fragment, is_declaration
from browl.caches import LRUCache
from browl.derived import DerivedReader
from browl.enums import AnnotationsLeftOut, EntityKind, JobStage, RenderPanel, UsageRootKind, UsageSource
from browl.frames import frame_groups
from browl.fuseki import CONSTRUCT_MAX_BYTES, FusekiClient, NamedQuery
from browl.jobs import JobContext
from browl.links import EntityLink
from browl.loading import dataset_name
from browl.owlapi import ntriples_ontology
from browl.page_cache import PageCache
from browl.pager import PageLink, Pager
from browl.precache.stage import pre_cache
from browl.precache.usage_table import PROPERTY_AXIOM_KINDS
from browl.property_usages import NodeUsages, PropertyUsages, read_property_usages
from browl.rdf import IRI, RDF, XSD_ANY_URI
from browl.render import STRIKES, FailureKey, Reply, WorkerLostError
from browl.settings import Settings
from browl.usage_tab import (
    UsageGroup,
    UsageTab,
    fetch_usage_fragments,
    read_usage_page,
    sorted_usages,
    usage_label,
)
from browl.usages import MAX_STREAMED_USAGES, OneSubject, Usage, UsageStore, read_usages
from tests.helpers import (
    LocalRenderer,
    TestClient,
    app_request,
    boxed,
    connect,
    fills,
    fuseki_dataset,
    loaded,
    make_app,
    make_settings,
    ontology_ntriples,
    render_macro,
    sent_query,
)
from tests.test_axiom_annotations import AXIOM, CYCLE, depth, nested_chain, note
from tests.test_usages import is_anonymous_assertion, usage_triples

pytestmark = pytest.mark.anyio

NS = "http://example.org/axioms#"
PANEL = {"path": "/axioms", "tab": "usage", "panel": "1"}
"""The query of a Usage tab panel alone on the test ontology's pages, but the fragment."""


@pytest.fixture(scope="module")
def anyio_backend() -> str:
    """Run the module's async tests and fixtures on asyncio, as the module-scoped fixtures need one backend."""
    return "asyncio"


@pytest.fixture(scope="module")
def ntriples(jvm: None) -> bytes:
    """Return the test ontology as N-Triples."""
    return ontology_ntriples()


@pytest.fixture(scope="module")
def settings(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Settings]:
    """Yield settings with a data directory of the module's own, as `DATA_DIR` too."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("DATA_DIR", str(tmp_path_factory.mktemp("data")))
        yield make_settings()


@pytest.fixture(scope="module")
async def store(fuseki_url: str, ntriples: bytes, settings: Settings) -> AsyncIterator[UsageStore]:
    """Yield a store of the test ontology."""
    async with loaded(fuseki_url, settings, {None: ntriples}, ()) as found:
        yield found


def entity_iris(settings: Settings, store: UsageStore) -> list[str]:
    """Return the IRIs of the store's entities."""
    with closing(connect(settings, store.generation)) as connection:
        return sorted({iri for (iri,) in connection.execute("SELECT iri FROM entity")})


def unlabelled(text: str) -> str:
    """Return an axiom's text without its anonymous individuals' labels, which a page gives in order (`_:b1`, …)."""
    return re.sub(r"_:b[0-9]+", "_:", text)


def lone_axiom(ntriples: bytes, closure: bool = False) -> owl.AnyAxiom:
    """Return the one axiom a usage's triples parse as, but unannotated declarations, without annotations.

    With `closure`, the assertions of anonymous individuals the closure brings along are left out
    (`tests.test_usages.parsed`).
    """
    with ntriples_ontology(ntriples) as ontology:
        found = [
            axiom.getAxiomWithoutAnnotations()
            for axiom in ontology.getAxioms()
            if (axiom.isAnnotated() or not is_declaration(axiom)) and not (closure and is_anonymous_assertion(axiom))
        ]
    [node] = convert_axioms(found)
    return node


@pytest.mark.parametrize("size", [1, 3, 50])
async def test_every_usage_once(
    store: UsageStore, settings: Settings, monkeypatch: pytest.MonkeyPatch, size: int
) -> None:
    """Check that every usage of every entity is on exactly one page, as the axiom it is alone, under its subject.

    Each page but the last holds exactly `PAGE_USAGES` axioms, one per usage, a property's too. A symmetric axiom
    between two is written with its subject first.
    """
    monkeypatch.setattr(browl.usage_tab, "PAGE_USAGES", size)
    for iri in entity_iris(settings, store):
        usages = await read_usages(store, iri)
        ordered = await store.derived.read(store.generation, functools.partial(sorted_usages, usages=usages))
        expected: Counter[tuple[str | None, str]] = Counter()
        for usage in usages:
            closure = usage.root is not None and usage.root.kind != UsageRootKind.ASSERTION
            axiom = lone_axiom(await usage_triples(store, iri, usage), closure)
            subject = usage.subject
            expected[subject, unlabelled((axiom if subject is None else axiom.with_first(subject)).manchester)] += 1
        found: Counter[tuple[str | None, str]] = Counter()
        pages = max(1, math.ceil(len(usages) / size))
        for page in range(1, pages + 1):
            chunk = ordered[(page - 1) * size : page * size]
            continued = page > 1 and bool(chunk) and ordered[(page - 1) * size - 1].subject == chunk[0].subject
            groups = (
                await read_usage_page(store, iri, chunk, continued, LocalRenderer(), max_bytes=CONSTRUCT_MAX_BYTES)
            ).groups
            assert [group.subject for group in groups] == list(dict.fromkeys(usage.subject for usage in chunk))
            for group in groups:
                on_page = sum(usage.subject == group.subject for usage in chunk)
                assert len(group.axioms) == on_page, (iri, page, group)
                found.update(
                    (group.subject, unlabelled(axiom.without_annotations().manchester)) for axiom in group.axioms
                )
        assert found == expected, iri


@pytest.fixture(scope="module")
def client(fuseki_url: str, ntriples: bytes, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TestClient]:
    """Yield a test client for an app serving the test ontology from Fuseki, with its derived database pre-cached."""
    generations: list[int] = []  # the app's, whose dataset is the test's; other stores keep theirs

    def name_of(generation: int) -> str:
        return name if generation in generations else dataset_name(generation)

    with pytest.MonkeyPatch.context() as patch, fuseki_dataset(fuseki_url, {None: ntriples}) as name:
        patch.setenv("DATA_DIR", str(tmp_path_factory.mktemp("app")))
        for module in (browl.precache.stage, browl.usages, browl.usage_tables):
            patch.setattr(module, "dataset_name", name_of)
        # Its tests build the usage table when they need it (`usage_table`).
        app = make_app(settings={"FUSEKI_URL": fuseki_url})

        async def stage(context: JobContext) -> None:
            generations.append(context.generation)
            async with httpx2.AsyncClient(base_url=fuseki_url, timeout=60) as http:
                await pre_cache(context, http)

        with TestClient(app) as test_client:
            app.state.jobs.register(JobStage.PRE_CACHING, stage)
            test_client.call(app.state.jobs.start)
            test_client.call(app.state.jobs.wait)
            yield test_client


@contextmanager
def usage_table(client: TestClient) -> Iterator[None]:
    """Build the usage table of the client's app's generation, so its pages read it; then delete it.

    Meanwhile the app has a new `UsageTables`, closed at the end, and empty `UsageCounts`, so counts come from the
    table. The app's own tables and counts are restored by hand: the module-scoped client keeps them, a closed
    `UsageTables` builds no more, and `MonkeyPatch.setattr` deletes a `State` attribute on undo.
    """
    app: Any = client.app
    state, settings, generation = app.state, app.state.settings, app.state.jobs.state.ready_generation
    tables = browl.usage_tables.UsageTables(settings.data_dir, state.sparql, state.derived.keys)
    kept = state.usage_tables, state.usage_counts
    state.usage_tables, state.usage_counts = tables, browl.usages.UsageCounts()
    try:
        client.call(tables.start, generation, ())
        client.call(tables.wait)
        assert not tables.failed(generation)
        yield
    finally:
        state.usage_tables, state.usage_counts = kept
        client.call(tables.close)
        browl.usage_tables.table_path(settings.data_dir, generation).unlink(missing_ok=True)


def panel(client: TestClient, name: str, **params: str) -> httpx2.Response:
    """Return the Usage tab panel of the test ontology's entity with this local name."""
    return client.get("/_browl/hash", params={**PANEL, "fragment": name, **params})


def test_order() -> None:
    """Check the tab's order: by subject's display name, case-folded, then IRI; no subject; subjects not in `entity`.

    A punned IRI sorts by its first entity's name, and one without a display name by its IRI. A subject's usages keep
    their order whatever order they're read in.
    """
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.execute("CREATE TABLE entity (id INTEGER PRIMARY KEY, iri TEXT, display_name TEXT)")
        rows = [
            (1, f"{NS}b", "beta"),
            (2, f"{NS}a", "Beta"),  # ties with b's casefolded name, so the IRI decides
            (3, f"{NS}z", "alpha"),
            (4, f"{NS}pun", "Gamma"),
            (5, f"{NS}pun", "aardvark"),  # the pun's second entity: not its sort name
            (6, f"{NS}m", None),  # sorts by its IRI, after the names
        ]
        connection.executemany("INSERT INTO entity VALUES (?, ?, ?)", rows)
        names = ["z", "a", "b", "pun", "m"]
        usages = [Usage(UsageSource.OBJECT, IRI(f"{NS}{name}"), predicate=IRI(f"{NS}p")) for name in names]
        usages.append(Usage(UsageSource.PREDICATE, IRI(f"{NS}a"), index=1))
        usages.append(Usage(UsageSource.PREDICATE, IRI(f"{NS}a"), index=0))
        usages.append(Usage(UsageSource.OBJECT, IRI("http://other.org/x"), predicate=IRI(f"{NS}p")))
        usages.append(Usage(UsageSource.OBJECT, IRI("http://another.org/x"), predicate=IRI(f"{NS}p")))
        usages.append(Usage(UsageSource.OBJECT, None))
        ordered = sorted_usages(connection, usages)
        assert sorted_usages(connection, reversed(usages)) == ordered
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(browl.usages, "LOOKUP_BATCH", 2)  # the names read in several queries
            assert sorted_usages(connection, usages) == ordered
    subjects = [usage.subject and usage.subject.removeprefix(NS) for usage in ordered]
    assert subjects == ["z", "a", "a", "a", "b", "pun", "m", None, "http://another.org/x", "http://other.org/x"]
    assert [usage.source for usage in ordered[1:4]] == ["object", "predicate", "predicate"]


def subjects_shown(page: str) -> list[str]:
    """Return the text of a Usage tab panel's subject headings, in order, without their markup."""
    found = re.findall(r"<dt>(.*?)</dt>", page, re.DOTALL)
    return [html.unescape(re.sub(r"<[^>]+>", "", heading)).strip() for heading in found]


LINE = re.compile(r'<dd dir="ltr" class="usage-line( usage-whole)?">(.*?)</dd>', re.DOTALL)
"""A Usage tab line: whether it spans the keyword's and the rest's columns, and its markup."""
ANNOTATIONS = ' <span class="axiom-annotations">'
"""Where a line's annotations start (`templates/annotations.html`'s `axiom_annotations`)."""


def split_annotations(line: str) -> tuple[str, str]:
    """Return a line's markup without its axiom annotations, and theirs: the outermost span, nested ones within it."""
    start = line.find(ANNOTATIONS)
    if start < 0:
        return line, ""
    depth, end = 0, start
    for tag in re.finditer(r"<span\b|</span>", line[start:]):
        depth += 1 if tag[0] == "<span" else -1
        if depth == 0:
            end = start + tag.end()
            break
    return line[:start] + line[end:], line[start:end]


SPLIT = re.compile(
    r'<span class="visually-hidden">(.*?)</span>\s*<span class="usage-keyword">(.*?)</span>\s*'
    r'<span class="usage-axiom">(.*)</span>\s*$',
    re.DOTALL,
)
"""A line in columns: the subject, for screen readers alone; the keyword; the rest."""


def plain(markup: str) -> str:
    """Return markup's text, as a screen reader reads it: without tags, spaces collapsed, the namespace `:`."""
    return " ".join(html.unescape(re.sub(r"<[^>]+>", "", markup)).split()).replace(NS, ":")


def lines_shown(page: str) -> list[str]:
    """Return the text of a Usage tab panel's axiom lines, in order, without their annotations or markup."""
    return [plain(split_annotations(line)[0]) for _, line in LINE.findall(page)]


def columns_shown(page: str) -> list[tuple[str, str] | str]:
    """Return a Usage tab panel's lines: each in columns as its keyword and the rest, or whole, as text."""
    found: list[tuple[str, str] | str] = []
    for whole, marked in LINE.findall(page):
        line = split_annotations(marked)[0]
        split = SPLIT.match(line)
        assert (split is None) == bool(whole), line
        found.append(plain(line) if split is None else (plain(split[2]), plain(split[3])))
    return found


def annotated_lines(page: str) -> list[tuple[str, str]]:
    """Return a panel's lines, each as its text without annotations, and its annotations' text, if any."""
    lines = []
    for _, line in LINE.findall(page):
        text, annotations = split_annotations(line)
        lines.append((plain(text), plain(annotations)))
    return lines


def annotations_shown(page: str) -> list[str]:
    """Return the text of each of a panel's lines' axiom annotations that has some, in order, without markup."""
    return [plain(annotations) for _, line in LINE.findall(page) if (annotations := split_annotations(line)[1])]


def test_subjects(client: TestClient) -> None:
    """Check a class's and a property's subjects: by name, then those with no single subject, then non-entities.

    Each line reads, for a screen reader, as its whole axiom, its subject in text only it reads where the line is in
    columns.
    """
    dog = panel(client, "Dog").text
    # rex, a declared individual, is an entity, so among the named subjects (P-47).
    assert subjects_shown(dog) == [f"{NS}Cat", f"{NS}Pet", f"{NS}rex", "No single subject"]
    assert lines_shown(dog) == [
        ":Cat :remark :Dog",  # an annotation assertion, by kind and text before Cat's other axiom
        ":Cat DisjointWith :Dog",
        ":Pet SubClassOf :Cat or :Dog",
        ":rex Type :Dog",
        "DLSafeRule(Body(ClassAtom(<:Dog> Variable(<:x>))) Head(ClassAtom(<:Animal> Variable(<:x>))))",
    ]
    assert columns_shown(dog) == [
        (":remark", ":Dog"),
        ("DisjointWith", ":Dog"),
        ("SubClassOf", ":Cat or :Dog"),
        ("Type", ":Dog"),
        "DLSafeRule(Body(ClassAtom(<:Dog> Variable(<:x>))) Head(ClassAtom(<:Animal> Variable(<:x>))))",
    ]
    assert "5 usages" not in plain(dog) and "usage-count" not in dog  # the count is in the tab's label only
    age = panel(client, "age").text
    assert subjects_shown(age) == [f"{NS}alice", f"{NS}Person", "No single subject"]
    # An anonymous individual's two values, each a usage of its own, and a negative assertion.
    assert lines_shown(age)[3:] == ["_:b1 :age 3", "_:b1 :age 4", "not (:bob :age 7)"]
    # An undeclared IRI is no entity, so its axioms are after those with no single subject: an anonymous individual's.
    aside = panel(client, "aside").text
    assert subjects_shown(aside) == ['<b>Heart</b> & "soul"', f"{NS}Seed", "No single subject", f"{NS}ghost"]
    assert lines_shown(aside) == [
        '<b>Heart</b> & "soul" SubClassOf :Organ',  # annotated with it (`test_any_uri_annotations`)
        ':Seed :aside "a seed\'s"',
        '_:b1 :aside "a dog\'s"',
        '<:ghost> :aside "a ghost\'s"',
    ]
    # By display name, case-folded: Heart's and Tricky's names start with "<b>" and "a <script>".
    assert subjects_shown(panel(client, "Animal").text)[:3] == [
        '<b>Heart</b> & "soul"',
        "a <script>alert(1)</script> 'quote'",
        f"{NS}Cat",
    ]
    has_part = panel(client, "hasPart").text
    assert subjects_shown(has_part) == ["No single subject"]
    assert len(lines_shown(has_part)) == 2  # its two general class axioms


def test_annotations(client: TestClient) -> None:
    """Check that every line shows its axiom's annotations after it, nested ones in boxes within their value's.

    Those of a written usage (Cat SubClassOf Animal) are fetched for the page, as are those of a usage found only
    through them (Tricky SubClassOf Animal, annotated with Fungus).
    """
    assert annotations_shown(panel(client, "Fungus").text) == ["[:remark: :Fungus]"]
    plant = panel(client, "Plant").text
    assert annotations_shown(plant) == ["[:note: nested [:remark: :Plant]]"]
    assert lines_shown(plant)[1] == ":Liver SubClassOf :Organ"
    # On Bladder's, carol's, Cat's, Kidney's and Liver's axioms, the n-ary DisjointClasses, an anonymous individual's
    # assertion, and the general class axiom.
    assert annotations_shown(panel(client, "note").text) == [
        "[:note: British]",
        "[:note: apart]",
        "[:note: typed]",
        "[:note: known]",
        "[:note: annotated]",
        "[:note: a source [:remark: :Bladder], second]",
        "[:note: en français]",
        "[:note: restricted]",
        "[:note: nested [:remark: :Plant]]",
        "[:note: n-ary] [:remark: :Mineral]",
        "[:note: seen]",
        "[:note: general]",
    ]
    # Written usages: literals matched by their digest, tagged ones too, nested annotations within.
    assert annotated_lines(panel(client, "comment").text)[:3] == [
        (':Bladder :comment "urinary bladder"@en-gb', "[:note: British]"),
        (':Kidney :comment "filters blood"', "[:note: a source [:remark: :Bladder], second]"),
        (':Kidney :comment "rein"@fr', "[:note: en français]"),
    ]
    assert annotated_lines(panel(client, "weight").text)[-1] == (":carol :weight 5", "[:note: typed]")
    # The entity as a written usage's predicate, with an IRI value; and as its object.
    assert (":carol :knows :dave", "[:note: known]") in annotated_lines(panel(client, "knows").text)
    # Kidney's restriction of partOf to Organ isn't annotated, though the page fetches its other one's annotations.
    organ = annotated_lines(panel(client, "Organ").text)
    assert (":Kidney SubClassOf part of some :Organ", "") in organ
    assert (":Kidney rdfs:seeAlso :Bladder", "[:remark: :Organ]") in organ
    assert "restricted" not in str(organ)
    animal = panel(client, "Animal").text
    assert annotations_shown(animal) == ["[:remark: :Fungus]", "[:note: annotated]"]
    assert ":Cat SubClassOf :Animal" in lines_shown(animal)
    # An annotated declaration, and axioms annotated with an entity they name too.
    assert annotations_shown(panel(client, "Seed").text) == ["[rdfs:seeAlso: :Seed]"] * 3


def test_any_uri_annotations(client: TestClient) -> None:
    """Check `xsd:anyURI` values in a usage's axiom annotations: links to entities' pages by name, or to a web URL.

    Heart's subclass axiom, on Organ's tab, has Seed's IRI, Heart's and a web URL as values (P-58); Seed is nowhere
    else on the tab. The tab's API response's `entities` has neither Seed nor the URL: the values are data values, not
    references to entities.
    """
    organ = panel(client, "Organ").text
    heart = '<a href="/axioms#Heart"><bdi>&lt;b&gt;Heart&lt;/b&gt; &amp; &#34;soul&#34;</bdi></a>'
    seed = f'<a href="/axioms#Seed"><bdi>{NS}Seed</bdi></a>'
    web = '<a href="https://example.org/heart" rel="nofollow noreferrer"><code dir="ltr">https://example.org/heart</code></a>'
    aside = f'<a href="/axioms#aside"><bdi>{NS}aside</bdi></a>'
    assert boxed(f"{aside}: {heart}, {seed}, {web}") in organ  # by shown name: "<b>Heart…", "http://…", "https://…"
    served = client.get("/_browl/api/v1/entity/usage", params={"iri": f"{NS}Organ"}).json()
    assert f"{NS}Heart" in served["entities"]  # as the axiom's subject
    assert not {f"{NS}Seed", "https://example.org/heart"} & set(served["entities"])


def test_annotation_property_linked(client: TestClient) -> None:
    """Check that an axiom annotation's property links to its page, as `rdfs:seeAlso` does on Seed's tab.

    It's a built-in one, used on Fruit's axioms, so the entities hook gives it a row (U-55).
    """
    seed = panel(client, "Seed").text
    assert seed.count('<a href="/www.w3.org/2000/01/rdf-schema#seeAlso"') == 3


def annotation_pairs(axiom: owl.AnyAxiom) -> list[tuple[str, str]]:
    """Return an axiom's annotations' properties and values: an IRI, or a literal's lexical form."""
    pairs: list[tuple[str, str]] = []
    for each in axiom.annotations:
        value = each.value
        shown = value.iri if isinstance(value, owl.IRIReference) else getattr(value, "lexical", "")
        pairs.append((each.property.iri, shown))
    return pairs


async def usage_lines(store: UsageStore, iri: str) -> list[tuple[str, list[tuple[str, str]]]]:
    """Return an entity's usages' axioms, on one page: each in Manchester syntax, with its annotations."""
    groups = (
        await read_usage_page(
            store, iri, await read_usages(store, iri), False, LocalRenderer(), max_bytes=CONSTRUCT_MAX_BYTES
        )
    ).groups
    return [(axiom.manchester, annotation_pairs(axiom)) for group in groups for axiom in group.axioms]


async def test_object_annotations(store: UsageStore) -> None:
    """Check an individual's usage as an assertion's object, with its axiom's annotations; its page waits for P-47."""
    assert await usage_lines(store, f"{NS}dave") == [
        (f"<{NS}carol> <{NS}knows> <{NS}dave>", [(f"{NS}note", "known")]),
        (f"<{NS}carol> SameAs <{NS}dave>", []),
    ]


def test_label(client: TestClient) -> None:
    """Check the Usage tab's label: fetched after an Overview renders, inline when the Usage tab is shown."""
    count = f"/_browl/usage-count?iri={NS.replace(':', '%3A').replace('/', '%2F').replace('#', '%23')}Dog"
    overview = client.get("/_browl/hash", params={"path": "/axioms", "fragment": "Dog"}).text
    assert f'<span\n      hx-get="{count}" hx-trigger="load" hx-target="this"' in overview
    response = client.get(count)
    assert (response.status_code, response.text, response.headers["X-Robots-Tag"]) == (200, "Usage (5)", "noindex")
    usage = client.get("/_browl/hash", params={"path": "/axioms", "fragment": "Dog", "tab": "usage"}).text
    assert "usage-count?" not in usage
    assert 'hx-sync="#tab-panel:replace">Usage (5)</a>' in usage
    assert client.get("/_browl/usage-count", params={"iri": f"{NS}nothing"}).status_code == 404
    assert client.get("/_browl/usage-count").status_code == 404


def test_pages(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check the paging: a subject split across pages marked "(continued)", links to the pages around, and a form."""
    monkeypatch.setattr(browl.usage_tab, "PAGE_USAGES", 1)
    first, second, last = (panel(client, "Dog", **({"page": page} if page else {})).text for page in ("", "2", "5"))
    assert subjects_shown(first) == [f"{NS}Cat"]
    assert subjects_shown(second) == [f"{NS}Cat (continued)"]
    assert '<small class="continued">(continued)</small>' in second
    assert re.search(r'value="2" id="usage-page" required\s+style="--digits: 1"> of 5</label>', second)
    assert second.index('<nav class="pager"') < second.index('<dl class="frame usage-frame">')
    # Previous, the form and Next fetch panels from the hash route; its URLs are `test_pager_hash_route`'s.
    nav = second[second.index('<nav class="pager"') : second.index("</nav>")]
    assert 'data-panel="/_browl/hash?' in nav
    assert nav.count('hx-get="/_browl/hash?path=%2Faxioms&amp;fragment=Dog&amp;') == 3
    assert 'rel="prev"' not in first and 'rel="next"' not in last
    assert '<span class="visually-hidden">Previous page</span></span>' in first  # in the faded arrow, not a link
    assert '<span class="visually-hidden">Next page</span></span>' in last
    assert "pager-off" not in second
    links = re.findall(r"<a .*?</a>", nav, re.DOTALL)
    assert [re.sub(r"<[^>]+>", "", each) for each in links] == ["Previous page", "Next page"]  # their hidden names
    assert 'id="usage-previous" rel="prev"' in links[0] and 'id="usage-next" rel="next"' in links[1]
    assert "<button" not in nav  # Enter in the page box goes to the page
    assert '<form method="get" action="/axioms#Dog" hx-get=' in first
    assert '<input type="hidden" name="tab" value="usage">' in first
    assert re.search(r'name="page" min="1" max="5"\s+value="1"', first)
    assert subjects_shown(last) == ["No single subject"]
    general = [panel(client, "hasPart", **({"page": page} if page else {})).text for page in ("", "2")]
    assert [subjects_shown(each) for each in general] == [["No single subject"], ["No single subject (continued)"]]
    by_iri = client.get("/_browl/iri", params={"iri": f"{NS}ghost", "tab": "usage"})  # not an entity
    assert by_iri.status_code == 404
    params = {"iri": f"{NS}Pet", "tab": "usage", "page": "2"}
    fallback = client.get("/_browl/iri", params=params, follow_redirects=False)
    assert fallback.status_code == 302
    assert fallback.headers["Location"] == "/axioms?tab=usage&page=2#Pet"


@pytest.mark.parametrize("page", ["0", "6", "-1", "01", "1.5", "two", "", "1e1", "999999999", "1000000000"])
def test_page_not_found(client: TestClient, monkeypatch: pytest.MonkeyPatch, page: str) -> None:
    """Check that a page that isn't a positive integer without leading zeros, or is past the last, is a 404."""
    monkeypatch.setattr(browl.usage_tab, "PAGE_USAGES", 1)
    assert panel(client, "Dog", page=page).status_code == 404
    assert client.get("/_browl/hash", params={**PANEL, "fragment": "Dog", "page": ["1", "1"]}).status_code == 404


def test_one_page(client: TestClient) -> None:
    """Check that a tab of one page has no paging, and an explicit first page is the same."""
    page = panel(client, "Dog").text
    assert '<nav class="pager"' not in page
    assert panel(client, "Dog", page="1").text == page
    assert panel(client, "Dog", page="2").status_code == 404


def test_preparing(client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """Check that an entity with more usages than streamed shows its count and "Preparing…", without reading them."""
    monkeypatch.setattr(browl.usage_tab, "MAX_STREAMED_USAGES", 4)

    async def never(*args: object) -> None:
        raise AssertionError("read the usages")

    with monkeypatch.context() as patch:
        patch.setattr(browl.usage_tab, "read_usages", never)
        page = panel(client, "Animal").text
    assert preparing(page) == ("10 usages. Preparing…", POLL)
    assert "<dl" not in page
    assert panel(client, "Animal", page="1").text == page

    async def three(*args: object) -> int:
        return 3

    monkeypatch.setattr(browl.usage_tab, "count_usages", three)  # fewer than it lists, which can't happen
    assert preparing(panel(client, "Animal").text) == ("3 usages. Preparing…", POLL)
    assert "Can't stream the usages of http://example.org/axioms#Animal" in caplog.text


def test_table_pages(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that once the usage table is ready, every entity's pages and label are those streamed before.

    An entity with more usages than are streamed is shown, not "Preparing…"; nothing is streamed or counted by Fuseki.
    """
    monkeypatch.setattr(browl.usage_tab, "PAGE_USAGES", 3)
    names = sorted({iri.removeprefix(NS) for iri in tab_iris(client) if iri.startswith(NS)})
    expected = {}
    for name in names:
        pages, page = [], 1
        while (response := panel(client, name, **({"page": str(page)} if page > 1 else {}))).status_code == 200:
            pages.append(response.text)
            page += 1
        count = client.get("/_browl/usage-count", params={"iri": f"{NS}{name}"}).text
        expected[name] = (pages, count)

    async def never(*args: object) -> None:
        raise AssertionError("streamed or counted by Fuseki")

    monkeypatch.setattr(browl.usage_tab, "read_usages", never)
    monkeypatch.setattr(browl.usages, "_corrections", never)
    monkeypatch.setattr(browl.usage_tab, "MAX_STREAMED_USAGES", 0)
    state: Any = client.app.state
    kept = state.usage_tables, state.usage_counts
    with usage_table(client):
        for name, (pages, count) in expected.items():
            for number, text in enumerate(pages, 1):
                assert panel(client, name, **({"page": str(number)} if number > 1 else {})).text == text, (name, number)
            assert panel(client, name, page=str(len(pages) + 1)).status_code == 404
            assert client.get("/_browl/usage-count", params={"iri": f"{NS}{name}"}).text == count
    assert state.usage_tables is kept[0]
    assert state.usage_counts is kept[1]


@pytest.mark.parametrize("table", [False, True], ids=["streamed", "table"])
def test_api_subject_pages(client: TestClient, monkeypatch: pytest.MonkeyPatch, table: bool) -> None:
    """Check that the API's pages of each subject's usages, together, are the axioms that `entity/usage` gives it.

    None of the test ontology's subjects has more than `PAGE_USAGES` of an entity, so `entity/usage` gives them all.
    With a smaller `PAGE_USAGES`, it gives those of the first page. Once the table is ready, nothing is streamed.
    """

    def get(route: str, **params: str | int) -> Any:
        response = client.get(f"/_browl/api/v1/{route}", params=params)
        assert response.status_code == 200, response.text
        return response.json()

    def texts(axioms: list[Any]) -> list[str]:
        return sorted(unlabelled(axiom["manchester"]) for axiom in axioms)

    async def never(*args: object) -> None:
        raise AssertionError("streamed")

    several = set()  # whether a subject, and none, was seen with more than a page of usages
    with usage_table(client) if table else nullcontext():
        if table:
            monkeypatch.setattr(browl.usage_tab, "read_usages", never)
            monkeypatch.setattr(browl.usage_tab, "MAX_STREAMED_USAGES", 0)
        for name in ("Animal", "Dog", "age", "remark", "partOf", "note"):
            groups = get("entity/usage", iri=f"{NS}{name}", page_size=100)["items"]
            with monkeypatch.context() as patch:
                patch.setattr(browl.api, "PAGE_USAGES", 2)
                cut_off = get("entity/usage", iri=f"{NS}{name}", page_size=100)["items"]
            for group, first in zip(groups, cut_off, strict=True):
                assert not group["more"]
                assert first["more"] == (group["usages"] > 2)
                subject = group["subject"]
                params: dict[str, str | int] = {"iri": f"{NS}{name}", "page_size": 2}
                if subject is not None:
                    params["subject"] = subject["iri"]
                pages = [
                    get("entity/usage/subject", page=page, **params)
                    for page in range(1, math.ceil(group["usages"] / 2) + 1)
                ]
                assert {page["total"] for page in pages} == {group["usages"]}
                assert all(page["subject"] == subject for page in pages)
                assert [len(page["items"]) for page in pages[:-1]] == [2] * (len(pages) - 1)
                assert texts([axiom for page in pages for axiom in page["items"]]) == texts(group["axioms"])
                assert texts(pages[0]["items"]) == texts(first["axioms"])
                past = {**params, "page": len(pages) + 1}
                assert client.get("/_browl/api/v1/entity/usage/subject", params=past).status_code == 404
                if len(pages) > 1:
                    several.add(subject is None)
        unused = get("entity/usage/subject", iri=f"{NS}Animal", subject="http://example.org/nothing")
        unrelated = get("entity/usage/subject", iri=f"{NS}Dog", subject=f"{NS}Kidney")
    assert several == {False, True}
    assert (unused["total"], unused["items"], unused["entities"]) == (0, [], {})
    assert unused["subject"]["iri"] == "http://example.org/nothing"
    assert (unrelated["total"], unrelated["subject"]["href"]) == (0, "/axioms#Kidney")  # an entity, so it's named


def test_property_tree_counts(client: TestClient) -> None:
    """Check the property trees' counts (P-74): each property's Usage tab's count less its property axioms."""
    state: Any = client.app.state
    generation = state.jobs.state.ready_generation
    kinds = ", ".join(str(int(kind)) for kind in PROPERTY_AXIOM_KINDS)

    def every(connection: sqlite3.Connection) -> list[tuple[int, str]]:
        return connection.execute(
            "SELECT c.node, e.iri FROM counts AS c JOIN entity AS e ON e.id = c.node"
            " WHERE c.hierarchy != 'class' AND c.node NOT IN (SELECT representative FROM equiv_group)"
        ).fetchall()

    nodes = client.call(state.derived.read, generation, every)
    with usage_table(client):

        def excluded(connection: sqlite3.Connection) -> dict[int, int]:
            rows = connection.execute(f"SELECT entity, count(*) FROM usage WHERE kind IN ({kinds}) GROUP BY entity")
            return dict(rows.fetchall())

        async def read() -> PropertyUsages:
            request = app_request(**state._state)
            return await read_property_usages(request, state.jobs.state, [node for node, _ in nodes])

        found = client.call(read)
        axioms = client.call(state.usage_tables.read, generation, excluded)
        assert found.state == state.usage_tables.state(generation) == "ready"
        assert any(each.property_axioms for each in found.nodes.values())
        for node, iri in nodes:
            label = client.get("/_browl/usage-count", params={"iri": iri}).text
            total = int("".join(filter(str.isdigit, label)))
            left_out = axioms.get(node, 0)  # none of them is punned
            expected = NodeUsages(total - left_out, left_out) if total > left_out else None
            assert found.nodes.get(node) == expected, iri


def tab_iris(client: TestClient) -> list[str]:
    """Return the IRIs of the entities the client's app serves."""
    app = client.app
    generation = app.state.jobs.state.ready_generation
    rows = client.call(
        app.state.derived.read,
        generation,
        lambda connection: connection.execute("SELECT DISTINCT iri FROM entity WHERE type != 'ontology'").fetchall(),
    )
    return [iri for (iri,) in rows]


POLL = "/_browl/hash?path=%2Faxioms&amp;fragment=Animal&amp;tab=usage&amp;panel=1"
"""Where Animal's tab panel, preparing, polls itself."""


def preparing(page: str) -> tuple[str, str | None] | None:
    """Return a Usage tab panel's "Preparing…" note, and the URL it polls, if any; None if it has none."""
    match = re.search(r'<p class="note" id="usage-preparing"(.*?)>(.*?)</p>', page, re.DOTALL)
    if match is None:
        return None
    attributes, text = match.groups()
    poll = re.fullmatch(r' hx-get="([^"]*)" hx-trigger="every 5s" hx-target="#tab-panel"', attributes)
    return " ".join(text.split()), poll and poll.group(1)


@pytest.mark.parametrize("ended", ["failed", "canceled"])
def test_preparing_polls(client: TestClient, monkeypatch: pytest.MonkeyPatch, ended: str) -> None:
    """Check that "Preparing…" polls its own page's panel, and says how long the table's build has left if known.

    If the build failed or was canceled, it says the usages can't be shown, without polling, as the API does.
    """
    monkeypatch.setattr(browl.usage_tab, "MAX_STREAMED_USAGES", 4)
    monkeypatch.setattr(browl.usage_tab, "PAGE_USAGES", 3)
    tables = client.app.state.usage_tables
    poll = POLL.replace("&amp;panel=1", "&amp;page=2&amp;panel=1")
    assert preparing(panel(client, "Animal", page="2").text) == ("10 usages. Preparing…", poll)
    monkeypatch.setattr(tables, "remaining_s", lambda generation: 130.0)
    assert preparing(panel(client, "Animal").text) == ("10 usages. Preparing… Ready in about 3 minutes.", POLL)
    monkeypatch.setitem(tables._ended, client.app.state.jobs.state.ready_generation, ended)
    page = panel(client, "Animal").text
    assert preparing(page) is None
    assert MESSAGE in page
    for route in ("entity/usage", "entity/usage/subject"):
        api = client.get(f"/_browl/api/v1/{route}", params={"iri": f"{NS}Animal"})
        assert "Retry-After" not in api.headers
        assert (api.status_code, api.json()) == (
            500,
            {"detail": "The entity has too many usages to list without the usage table, which isn't available."},
        )


def test_no_usages(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that an entity with no usages says so."""

    async def none(*args: object) -> int:
        return 0

    monkeypatch.setattr(browl.usage_tab, "count_usages", none)
    page = panel(client, "Dog").text
    assert '<p class="note">None.</p>' in page
    assert "<dl" not in page
    assert panel(client, "Dog", page="2").status_code == 404


MESSAGE = "The usages can't be shown just now."
TOO_LARGE = "This page's usages are too large to show here."


@pytest.mark.parametrize("failing", ["count_usages", "read_usages", "fetch_usage_fragments", "render"])
def test_failure(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failing: str
) -> None:
    """Check that a failed count, read, fetch or render fails only the tab's content, with a message, and is logged."""

    async def fail(*args: object) -> None:
        raise (browl.render.RenderFailedError if failing == "render" else browl.fuseki.SparqlError)("no luck")

    if failing == "render":  # the app's renderer, as the page reaches it
        monkeypatch.setattr(client.app.state.renderer, "usage_axioms", fail)
    else:
        monkeypatch.setattr(browl.usage_tab, failing, fail)
    response = panel(client, "Dog")
    assert response.status_code == 200
    assert MESSAGE in response.text
    [record] = [record for record in caplog.records if record.name == "browl.usage_tab"]
    assert record.levelname == "ERROR"
    assert "no luck" in (record.getMessage() if failing == "render" else str(record.exc_info and record.exc_info[1]))
    if failing == "count_usages":
        count = client.get("/_browl/usage-count", params={"iri": f"{NS}Dog"})
        assert (count.status_code, count.text) == (200, "Usage")


def test_failure_keys(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check a Usage page's failure key: its generation, IRI and page, so a failed page fails, but not the next.

    A page of one subject's usages has the subject in its key too. A page without usages isn't rendered.
    """
    calls: list[bytes] = []

    class OutOfHeap(LocalRenderer):
        async def call(self, request: bytes) -> Reply:
            calls.append(request)
            raise WorkerLostError("the worker ended with exit status 3", out_of_heap=True)

    monkeypatch.setattr(browl.usage_tab, "PAGE_USAGES", 1)
    renderer = OutOfHeap()
    monkeypatch.setitem(client.app.state._state, "renderer", renderer)
    for _ in range(2):
        assert MESSAGE in panel(client, "Dog").text
    assert len(calls) == 1  # failed at once, so not rendered again
    assert MESSAGE in panel(client, "Dog", page="2").text
    assert len(calls) == 2
    generation = client.app.state.jobs.state.ready_generation
    key = FailureKey(generation, f"{NS}Dog", RenderPanel.USAGE, (1, 1, None))
    expected = {key: STRIKES, key._replace(page=(2, 1, None)): STRIKES}
    assert renderer.failures._strikes == expected
    for subject, status in (("Cat", 500), ("Dog", 500), ("Kidney", 200)):  # Kidney doesn't use Animal
        params = {"iri": f"{NS}Animal", "subject": f"{NS}{subject}", "page_size": "7"}
        assert client.get("/_browl/api/v1/entity/usage/subject", params=params).status_code == status
        if status == 500:
            page = (1, 7, OneSubject(IRI(f"{NS}{subject}")))
            expected[FailureKey(generation, f"{NS}Animal", RenderPanel.USAGE, page)] = STRIKES
    assert len(calls) == 4
    assert renderer.failures._strikes == expected


def test_too_many_iris(client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """Check that a page whose axioms mention too many IRIs says so, rather than fetch, parse and link them all."""
    monkeypatch.setattr(browl.axioms, "MAX_FRAGMENT_IRIS", 2)
    page = panel(client, "Dog").text
    assert TOO_LARGE in page
    assert "mentions" in caplog.text and "more than 2" in caplog.text


def test_too_large(client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """Check that a page whose fragments, or a property's values, are past a render's input limit says so.

    The limit caps each query's result (`RENDER_MAX_BYTES`), and the page's fragments together.
    """
    limit_input(client, monkeypatch, 40)
    assert TOO_LARGE in panel(client, "Animal").text  # a query's result
    assert "the page's fragments are too large: the result is larger than 40 bytes" in caplog.text
    assert TOO_LARGE in panel(client, "age").text  # `:alice :age 42`: its values, read first
    assert "the page's values are too large: the result is longer than 40 characters" in caplog.text


def limit_input(client: TestClient, monkeypatch: pytest.MonkeyPatch, max_bytes: int) -> None:
    """Set the client's app's limit on a render's input (`RENDER_MAX_BYTES`)."""
    # Into `State`'s dict: monkeypatch's `setitem` needs a `get`, which `State` lacks, and its `setattr` would delete
    # the attribute on undo, as it isn't in the instance's `__dict__`.
    state = client.app.state._state
    monkeypatch.setitem(state, "settings", state["settings"].model_copy(update={"render_max_bytes": max_bytes}))


LIMIT_LINE = f"<{NS}Cat> <http://www.w3.org/2000/01/rdf-schema#subClassOf> <{NS}Animal> .\n"
"""The triple a page of Animal's usages writes in for `LIMIT_USAGE`."""
LIMIT_USAGE = Usage(UsageSource.OBJECT, IRI(f"{NS}Cat"), IRI("http://www.w3.org/2000/01/rdf-schema#subClassOf"))


class NoDerived(DerivedReader):
    """A derived database reader that fails any read, for a store whose test reads only from Fuseki."""

    def __init__(self) -> None:
        """Read from no directory."""
        super().__init__(Path(), {})

    async def read[T](self, generation: int, function: Callable[[sqlite3.Connection], T]) -> T:
        """Fail: the test reads only from Fuseki."""
        raise AssertionError("the derived database was read")


def limit_store(types: str, annotations: str = "") -> UsageStore:
    """Return a store whose Fuseki answers the types query with `types`, the annotations' with `annotations`."""

    def fuseki(request: httpx2.Request) -> httpx2.Response:
        query, _ = sent_query(request)
        if fills(browl.usage_tab._TYPES, browl.usage_tab._NO_IRIS, query):
            text = types
        elif fills(browl.usage_tab._ANNOTATIONS, browl.usage_tab._NO_ANNOTATED, query):
            text = annotations
        else:
            raise AssertionError(f"fetch_usage_fragments sent another query: {query}")
        return httpx2.Response(200, text=text, headers={"Content-Type": "application/n-triples"})

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(fuseki), base_url="http://fuseki")
    return UsageStore(FusekiClient(client), NoDerived(), 1, ())


def types_of(size: int) -> str:
    """Return a types query's result of about `size` bytes, a class's type, and padding in its IRI."""
    line = f"<{NS}Cat> <{RDF}type> <http://www.w3.org/2002/07/owl#Class> .\n"
    return line.replace(f"{NS}Cat", f"{NS}Cat{'x' * max(0, size - len(line))}") if size > len(line) else line


@pytest.mark.parametrize("case", ["types-too-large", "together-too-large"])
async def test_limit_types(case: str) -> None:
    """Check that the IRIs' types, past the input limit themselves or with the fragments, make the page too large."""
    types = types_of(100)
    if case == "types-too-large":
        max_bytes, match = len(types) - 1, "the page's IRIs' types are too large"
    else:
        max_bytes = len(LIMIT_LINE) + len(types) - 1
        match = f"the page's fragments come to {len(LIMIT_LINE) + len(types):,} bytes, more than {max_bytes:,}"
    with pytest.raises(browl.axioms.TooManyAxiomsError, match=match):
        await fetch_usage_fragments(limit_store(types), f"{NS}Animal", [LIMIT_USAGE], max_bytes)


async def test_limit_annotations_after_types(caplog: pytest.LogCaptureFixture) -> None:
    """Check that annotations within the limit, but past it with their IRIs' types, are left out, with one warning."""
    types = types_of(60)
    store = limit_store(types, CAT_REIFIED + f'_:big <{NS}note> "a note" .\n')
    fragments = await fetch_usage_fragments(store, f"{NS}Animal", [LIMIT_USAGE], CONSTRUCT_MAX_BYTES)
    assert fragments.annotations and fragments.annotations_left_out is None
    size = len(fragments.subject) + len(fragments.annotations)  # each with the types
    fragments = await fetch_usage_fragments(store, f"{NS}Animal", [LIMIT_USAGE], size - 1)
    assert fragments.annotations == b""
    assert fragments.annotations_left_out == AnnotationsLeftOut.TOO_MANY
    assert fragments.subject == (LIMIT_LINE + types).encode()
    assert caplog.text.count("without their annotations, which are too many") == 1


def test_checked_together() -> None:
    """Check that a page's fragments, each within the limit, are too large together."""
    with pytest.raises(browl.axioms.TooManyAxiomsError, match="the page's fragments come to 60 bytes, more than 40"):
        triple = f"<x:{'a' * 11}> <x:p> <x:o> .\n".encode()  # 30 bytes
        browl.usage_tab._checked(triple, triple, b"", b"", b"", 40)


ANNOTATIONS_TOO_MANY = "These usages' annotations are too many to show here."
ANNOTATIONS_FAILED = "These usages' annotations can't be shown just now."


def answer_annotations(monkeypatch: pytest.MonkeyPatch, answer: Callable[[], bytes]) -> None:
    """Make the Usage tab's annotations query answer with what `answer` returns, or raises; the others as they are."""
    construct = browl.usage_tab._construct

    async def patched(store: UsageStore, query: NamedQuery, empty: str, rows: Sequence[str], max_bytes: int) -> bytes:
        if query == browl.usage_tab._ANNOTATIONS:
            return answer()
        return await construct(store, query, empty, rows, max_bytes)

    monkeypatch.setattr(browl.usage_tab, "_construct", patched)


CAT_REIFIED = (
    f"_:big <http://www.w3.org/1999/02/22-rdf-syntax-ns#type> <http://www.w3.org/2002/07/owl#Axiom> .\n"
    f"_:big <http://www.w3.org/2002/07/owl#annotatedSource> <{NS}Cat> .\n"
    "_:big <http://www.w3.org/2002/07/owl#annotatedProperty> <http://www.w3.org/2000/01/rdf-schema#subClassOf> .\n"
    f"_:big <http://www.w3.org/2002/07/owl#annotatedTarget> <{NS}Animal> .\n"
)
"""The reification of `Cat SubClassOf Animal`, on Animal's Usage tab, for annotations to be added to."""


def test_too_many_annotations(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Check that 3,000 annotations on one usage's reified axiom are left out, with a note, and the page shown.

    The OWLAPI's parse of them grows with the square of their number (`browl.axioms.MAX_FRAGMENT_ANNOTATIONS`).
    """
    assert browl.usage_tab.MAX_FRAGMENT_ANNOTATIONS < 3_000
    notes = "".join(f'_:big <{NS}note> "{i}" .\n' for i in range(3_000))
    answer_annotations(monkeypatch, lambda: (CAT_REIFIED + notes).encode())
    page = panel(client, "Animal").text
    assert ":Cat SubClassOf :Animal" in lines_shown(page)
    assert "[:note: annotated]" not in annotations_shown(page)
    assert ANNOTATIONS_TOO_MANY in page
    assert "without their annotations, which are too many" in caplog.text


@pytest.mark.parametrize("cap", ["bytes", "iris"])
def test_annotations_past_caps(client: TestClient, monkeypatch: pytest.MonkeyPatch, cap: str) -> None:
    """Check that annotations that alone take a page's fragments past their byte or IRI cap are left out, with a note.

    The page, within the cap without them, is shown.
    """
    if cap == "bytes":
        limit_input(client, monkeypatch, 20_000)
        notes = f'_:big <{NS}note> "{"x" * 20_000}" .\n'
    else:
        monkeypatch.setattr(browl.usage_tab, "MAX_FRAGMENT_IRIS", 100)
        notes = "".join(f"_:big <{NS}note> <{NS}n{i}> .\n" for i in range(100))
    within = panel(client, "Animal").text
    assert "[:note: annotated]" in annotations_shown(within)
    assert ANNOTATIONS_TOO_MANY not in within
    answer_annotations(monkeypatch, lambda: (CAT_REIFIED + notes).encode())
    page = panel(client, "Animal").text
    assert ":Cat SubClassOf :Animal" in lines_shown(page)
    assert not annotations_shown(page)
    assert ANNOTATIONS_TOO_MANY in page


def test_too_many_own_annotations(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a page whose usages' own fragment holds too many annotations says it's too large."""
    monkeypatch.setattr(browl.usage_tab, "MAX_FRAGMENT_ANNOTATIONS", 0)
    assert TOO_LARGE in panel(client, "Fungus").text  # a usage found through its annotations alone


@pytest.mark.parametrize(
    ("error", "note", "level"),
    [
        (browl.fuseki.SparqlError("no luck"), ANNOTATIONS_FAILED, "ERROR"),
        (browl.fuseki.ResultTooLargeError("too long"), ANNOTATIONS_TOO_MANY, "WARNING"),
    ],
    ids=["failed", "too-large"],
)
def test_annotations_query_fails(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
    note: str,
    level: str,
) -> None:
    """Check that a failed or too large annotations query leaves only the annotations out, with a note, logged."""

    def fail() -> bytes:
        raise error

    answer_annotations(monkeypatch, fail)
    page = panel(client, "Animal")
    assert page.status_code == 200
    assert ":Cat SubClassOf :Animal" in lines_shown(page.text)
    assert "[:note: annotated]" not in annotations_shown(page.text)
    assert note in page.text
    [record] = [record for record in caplog.records if record.name == "browl.usage_tab"]
    assert record.levelname == level


@pytest.fixture
def page_cache(client: TestClient) -> Iterator[PageCache]:
    """Give the client's app a page cache of 10 pages for the test, then put its own back (by hand: `usage_table`)."""
    state: Any = client.app.state
    kept, state.page_cache = state.page_cache, LRUCache(10)
    try:
        yield state.page_cache
    finally:
        state.page_cache = kept


def test_not_cached_table_failure(client: TestClient, monkeypatch: pytest.MonkeyPatch, page_cache: PageCache) -> None:
    """Check that a panel whose usage table failed to read isn't cached, and one that's read is."""
    real = browl.usage_tab.read_table_page

    async def fail(*args: object) -> None:
        raise sqlite3.DatabaseError("disk gone")

    monkeypatch.setattr(browl.usage_tab, "read_table_page", fail)
    assert MESSAGE in panel(client, "Animal").text
    assert page_cache.cache_info().currsize == 0
    monkeypatch.setattr(browl.usage_tab, "read_table_page", real)
    panel(client, "Animal")
    assert page_cache.cache_info().currsize == 1


@pytest.mark.parametrize(
    ("error", "kept"),
    [(browl.fuseki.SparqlError("no luck"), 0), (browl.fuseki.ResultTooLargeError("too long"), 1)],
    ids=["failed", "too-large"],
)
def test_not_cached_annotations_failed(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, page_cache: PageCache, error: Exception, kept: int
) -> None:
    """Check that a panel whose usages' annotations failed isn't cached, but one whose are too many is."""

    def fail() -> bytes:
        raise error

    answer_annotations(monkeypatch, fail)
    assert panel(client, "Animal").status_code == 200
    assert page_cache.cache_info().currsize == kept


def test_too_large_cached(client: TestClient, monkeypatch: pytest.MonkeyPatch, page_cache: PageCache) -> None:
    """Check that a panel whose usages are too large to show is cached: it stays so until the next load."""
    monkeypatch.setattr(browl.usage_tab, "MAX_FRAGMENT_ANNOTATIONS", 0)
    assert TOO_LARGE in panel(client, "Fungus").text
    assert page_cache.cache_info().currsize == 1


def test_unlisted(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that usages counted but not listed, such as some in anonymous individuals, make no pages past those listed.

    An entity with none listed says so.
    """
    monkeypatch.setattr(browl.usage_tab, "PAGE_USAGES", 1)
    listed = browl.usage_tab.read_usages

    async def fewer(store: UsageStore, iri: str, limit: int = MAX_STREAMED_USAGES) -> list[Usage]:
        return (await listed(store, iri, limit))[:-1]

    monkeypatch.setattr(browl.usage_tab, "read_usages", fewer)
    assert re.search(r'max="4"\s+value="4"', panel(client, "Dog", page="4").text)  # its count is 5
    assert panel(client, "Dog", page="5").status_code == 404

    async def none(*args: object) -> list[Usage]:
        return []

    monkeypatch.setattr(browl.usage_tab, "read_usages", none)
    page = panel(client, "Dog").text
    assert "None of these usages can be listed here." in page
    assert "<dl" not in page and '<nav class="pager"' not in page
    whole = client.get("/_browl/hash", params={"path": "/axioms", "fragment": "Dog", "tab": "usage"}).text
    assert 'hx-sync="#tab-panel:replace">Usage (5)</a>' in whole  # the count, unlisted usages included
    assert panel(client, "Dog", page="2").status_code == 404


def test_tab_json() -> None:
    """Check that a page of the tab round-trips through JSON, its axioms with their fields and annotations."""
    note = owl.Entity(kind=EntityKind.ANNOTATION_PROPERTY, iri=IRI(f"{NS}note"))
    cat, animal = (owl.Entity(kind=EntityKind.CLASS, iri=IRI(f"{NS}{name}")) for name in ("Cat", "Animal"))
    value = owl.Literal(lexical="x", datatype=IRI("http://www.w3.org/2001/XMLSchema#string"))
    annotated = owl.SubClassOf(sub=cat, super=animal, annotations=(owl.Annotation(property=note, value=value),))
    assertion = owl.AnnotationAssertion(subject=owl.IRIReference(iri=cat.iri), property=note, value=value)
    tab = UsageTab(
        count=2,
        page=1,
        pages=1,
        groups=[UsageGroup(subject=IRI(cat.iri), continued=True, axioms=[annotated, assertion])],
    )
    assert UsageTab.model_validate_json(tab.model_dump_json()) == tab
    assert usage_label(None) == "Usage"
    assert usage_label(12345) == "Usage (12,345)"


def test_pager_fallback_url() -> None:
    """Check that the paging of a page at a URL with a query, a fallback URL, keeps that query in its form's fields."""
    request = Request({"type": "http", "root_path": "/root", "headers": []})
    at = browl.lookup._TabUrls("/_browl/iri?iri=urn%3Aexample%3Ax")
    tab = UsageTab(count=120, page=2, pages=3, groups=[])
    pager = browl.lookup._pager(request, at, tab)
    assert pager is not None
    page = "/root/_browl/iri?iri=urn%3Aexample%3Ax&tab=usage"
    assert (pager.previous, pager.panel, pager.next) == (
        PageLink(page, f"{page}&panel=1"),
        f"{page}&page=2&panel=1",
        PageLink(f"{page}&page=3", f"{page}&page=3&panel=1"),
    )
    assert (pager.action, pager.fields) == ("/root/_browl/iri", [("iri", "urn:example:x"), ("tab", "usage")])
    assert pager.action_panel == "/root/_browl/iri?panel=1"  # the fields give the IRI
    assert browl.lookup._pager(request, at, UsageTab(count=50, page=1, pages=1, groups=[])) is None
    assert browl.lookup._pager(request, at, UsageTab(count=None, page=1, pages=None, groups=None)) is None


def test_pager_hash_route() -> None:
    """Check that the paging of a hash entity's page links its page URLs, but fetches panels from the hash route."""
    request = Request({"type": "http", "root_path": "", "headers": []})
    at = browl.lookup._TabUrls("/onto", "Foo", "/_browl/hash?path=/onto&fragment=Foo")
    pager = browl.lookup._pager(request, at, UsageTab(count=120, page=2, pages=3, groups=[]))
    assert pager is not None
    panel = "/_browl/hash?path=/onto&fragment=Foo&tab=usage"
    assert (pager.previous, pager.panel, pager.next) == (
        PageLink("/onto?tab=usage#Foo", f"{panel}&panel=1"),
        f"{panel}&page=2&panel=1",
        PageLink("/onto?tab=usage&page=3#Foo", f"{panel}&page=3&panel=1"),
    )
    assert (pager.action, pager.fields) == ("/onto#Foo", [("tab", "usage")])
    assert pager.action_panel == "/_browl/hash?path=/onto&fragment=Foo&panel=1"


@pytest.mark.parametrize(("pages", "digits"), [(2, "1"), (9, "1"), (21, "2"), (1234, "4")])
def test_pager_digits(pages: int, digits: str) -> None:
    """Check that the page box's `--digits` is the page count's, which the stylesheet raises to at least 2."""
    pager = Pager(name="Usage", page=1, pages=pages, more=False, previous=None, next=None, action="/x", fields=[])
    nav = render_macro("pager.html", "pager_nav", pager)
    assert re.search(rf'max="{pages}"\s+value="1" id="usage-page" required style="--digits: {digits}">', nav)
    assert f"of {pages:,}</label>" in nav


def test_java_failure(jvm: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a Java exception while reading a page's axioms is a `FragmentError`, which fails only the tab."""

    def fail(*args: object) -> None:
        raise jpype.JClass("java.lang.IllegalStateException")("no luck")

    monkeypatch.setattr(usage_axioms, "convert_axioms", fail)
    triples = f"{CLASSES}<{NS}A> {SUBCLASS} <{NS}E> .\n".encode()
    with pytest.raises(browl.owlapi.FragmentError, match="no luck"):
        usage_axioms.usage_axioms(triples, b"", f"{NS}E", {f"{NS}A": 1})


async def test_fragment_types(store: UsageStore) -> None:
    """Check that a page's fragment has the declaration types of the IRIs it mentions, and no others' or other types.

    Another entity's class assertions or characteristics would add axioms to the page.
    """
    usages = await read_usages(store, f"{NS}Animal")
    lines = (
        (await fetch_usage_fragments(store, f"{NS}Animal", usages, CONSTRUCT_MAX_BYTES)).subject.decode().splitlines()
    )
    part_of = f"<{NS}partOf> {RDF_TYPE}"
    assert f"{part_of} <{OWL_NS}ObjectProperty> ." in lines  # in Heart's and Liver's superclasses
    assert f"{part_of} <{OWL_NS}TransitiveProperty> ." not in lines
    assert not [line for line in lines if line.startswith(f"<{NS}ssn> ")]  # on no page of Animal's


OWL_NS = "http://www.w3.org/2002/07/owl#"
RDF_TYPE = "<http://www.w3.org/1999/02/22-rdf-syntax-ns#type>"
SUBCLASS = "<http://www.w3.org/2000/01/rdf-schema#subClassOf>"
CLASSES = "".join(f"<{NS}{name}> {RDF_TYPE} <{OWL_NS}Class> .\n" for name in "ABCDE")
"""Declarations of classes A to E."""


def test_shared_and_unclaimed(jvm: None, caplog: pytest.LogCaptureFixture) -> None:
    """Check that an axiom about two subjects goes to the first that lacks one, and one about none is left out, logged.

    None should be about none (DESIGN.md §2.8). A fragment the OWLAPI can't parse fails.
    """
    triples = (
        f"{CLASSES}<{NS}A> <{OWL_NS}disjointWith> <{NS}B> .\n<{NS}B> {SUBCLASS} <{NS}E> .\n"
        f"<{NS}C> {SUBCLASS} <{NS}E> .\n"  # about C, which isn't a subject here
    ).encode()
    general = f"{CLASSES}<{NS}D> {SUBCLASS} <{NS}E> .\n".encode()
    subjects = {f"{NS}A": 1, f"{NS}B": 1}
    by_subject, rest = usage_axioms.usage_axioms(triples, general, f"{NS}E", subjects)
    texts = {subject: [axiom.manchester.replace(NS, "") for axiom in axioms] for subject, axioms in by_subject.items()}
    assert texts == {f"{NS}A": ["<A> DisjointWith <B>"], f"{NS}B": ["<B> SubClassOf <E>"]}
    assert [axiom.manchester.replace(NS, "") for axiom in rest] == ["<D> SubClassOf <E>"]
    assert "Leaving out 1 axioms of a page of the usages of http://example.org/axioms#E" in caplog.text
    with pytest.raises(browl.owlapi.FragmentError, match="couldn't parse"):
        usage_axioms.usage_axioms(b"not N-Triples", b"", f"{NS}E", subjects)


async def test_blank_object(jvm: None, fuseki_url: str, settings: Settings) -> None:
    """Check a property's usage whose object is blank, an anonymous individual: its triple is fetched by its label."""
    remark = f"<{NS}remark>"
    triples = f"{CLASSES}{remark} {RDF_TYPE} <{OWL_NS}AnnotationProperty> .\n<{NS}A> {remark} _:x .\n"
    async with loaded(fuseki_url, settings, {None: triples.encode()}, ()) as blank:
        [usage] = await read_usages(blank, f"{NS}remark")
        [group] = (
            await read_usage_page(blank, f"{NS}remark", [usage], False, LocalRenderer(), max_bytes=CONSTRUCT_MAX_BYTES)
        ).groups
    assert group.subject == f"{NS}A"
    assert [axiom.manchester for axiom in group.axioms] == [f"<{NS}A> <{NS}remark> _:b1"]


async def test_imports(fuseki_url: str, ntriples: bytes, settings: Settings, store: UsageStore) -> None:
    """Check that with some triples in a named graph, as an import's, seen with the imports, pages are the same.

    Blank nodes stay in the default graph, since each load names its own.
    """
    subjects = (f"<{NS}Dog> ", f"<{NS}Cat> ", f"<{NS}Liver> ", f"<{NS}Tricky> ", f"<{NS}remark> ")
    lines = ntriples.decode().splitlines(keepends=True)
    moved = [line.startswith(subjects) and " _:" not in line for line in lines]
    named = "".join(line for line, move in zip(lines, moved, strict=True) if move).encode()
    rest = "".join(line for line, move in zip(lines, moved, strict=True) if not move).encode()
    graphs = {None: rest, "http://example.org/imported": named}
    async with loaded(fuseki_url, settings, graphs, browl.fuseki.UNION_GRAPHS) as split:
        for name in ("Animal", "Fungus", "Plant", "remark", "Dog", "note"):
            iri = f"{NS}{name}"
            pages = []
            for each in (store, split):
                usages = await read_usages(each, iri)
                ordered = await each.derived.read(each.generation, functools.partial(sorted_usages, usages=usages))
                pages.append(
                    (
                        await read_usage_page(
                            each,
                            iri,
                            ordered[: browl.usage_tab.PAGE_USAGES],
                            False,
                            LocalRenderer(),
                            max_bytes=CONSTRUCT_MAX_BYTES,
                        )
                    ).groups
                )
            assert pages[0] == pages[1], name
            assert pages[0]


SPLIT_KINDS = {
    "AnnotationAssertion",
    "AnnotationPropertyDomain",
    "AnnotationPropertyRange",
    "ClassAssertion",
    "DataPropertyAssertion",
    "DataPropertyDomain",
    "DataPropertyRange",
    "DatatypeDefinition",
    "DifferentIndividuals",
    "DisjointClasses",
    "DisjointDataProperties",
    "DisjointObjectProperties",
    "DisjointUnion",
    "EquivalentClasses",
    "EquivalentObjectProperties",
    "HasKey",
    "InverseObjectProperties",
    "ObjectPropertyAssertion",
    "ObjectPropertyDomain",
    "ObjectPropertyRange",
    "SameIndividual",
    "SubAnnotationPropertyOf",
    "SubClassOf",
    "SubDataPropertyOf",
    "SubObjectPropertyOf",
}
"""The kinds of axiom in `axioms.ofn` shown in columns under their subject: those that start with it and a keyword."""
WHOLE_KINDS = {
    "AsymmetricObjectProperty",
    "Declaration",  # annotated, in functional syntax (`browl.owl.OtherAxiom`)
    "DifferentIndividuals",  # with three members, a list, as are the others below
    "DisjointClasses",
    "DisjointDataProperties",
    "DisjointObjectProperties",
    "EquivalentDataProperties",  # always a list
    "FunctionalDataProperty",
    "FunctionalObjectProperty",
    "InverseFunctionalObjectProperty",
    "IrreflexiveObjectProperty",
    "NegativeDataPropertyAssertion",
    "NegativeObjectPropertyAssertion",
    "ReflexiveObjectProperty",
    "SubPropertyChainOf",  # owned by the property it implies, which comes last
    "SymmetricObjectProperty",
    "TransitiveObjectProperty",
}
"""The kinds shown whole under their subject, spanning both columns: those that don't start with it and a keyword."""


def column_kinds(ntriples: bytes) -> tuple[set[tuple[str, bool]], list[tuple[str, str]]]:
    """Return each kind of axiom about each IRI in the ontology, and whether it's in columns under that IRI.

    Also return, for each in columns, its subject, keyword and rest put together, and its whole text.
    """
    kinds: set[tuple[str, bool]] = set()
    texts: list[tuple[str, str]] = []
    with ntriples_ontology(ntriples) as ontology:
        for entity in ontology.getSignature():
            iri = str(entity.getIRI())
            for node in convert_axioms(axioms_about(ontology, iri)):
                node = node.with_first(iri)
                split = node.subject_split(iri)
                kinds.add((node.kind, split is not None))
                if split is not None:
                    parts = (split.subject,), split.keyword, split.rest
                    texts.append((" ".join(owl.manchester_text(part) for part in parts), node.manchester))
    return kinds, texts


def test_columns_by_kind(jvm: None, ntriples: bytes) -> None:
    """Check which kinds of axiom are shown in columns under their subject, and that their parts make the whole."""
    kinds, texts = column_kinds(ntriples)
    assert kinds == {(kind, True) for kind in SPLIT_KINDS} | {(kind, False) for kind in WHOLE_KINDS}
    assert texts
    for joined, whole in texts:
        assert joined == whole
    other = owl.OtherAxiom(axiom_type="DLSafeRule", functional="DLSafeRule(Body() Head())")
    assert other.subject_split(f"{NS}Dog") is None


def test_columns(client: TestClient) -> None:
    """Check the columns: a line in them reads, for a screen reader, as the whole axiom; others span both.

    Those are a chain, which its implied property owns, an n-ary axiom in the group with no subject, and a general
    class axiom; an `OtherAxiom` is in `test_subjects`.
    """
    has_parent = panel(client, "hasParent").text
    assert columns_shown(has_parent) == [
        ":hasParent o :hasParent SubPropertyOf: :hasAncestor",
        ("InverseOf", ":hasParent"),
        ("SubPropertyOf:", ":hasParent"),
        ":hasParent o :hasBrother SubPropertyOf: :hasUncle",
        ("SubClassOf", ":hasParent max 2 owl:Thing"),
        ("SubClassOf", ":hasParent min 1 :Person"),
    ]
    assert lines_shown(has_parent)[1:3] == [":hasChild InverseOf :hasParent", ":hasMother SubPropertyOf: :hasParent"]
    note = panel(client, "note").text
    assert [line for line in columns_shown(note) if isinstance(line, str)] == [
        "DisjointClasses: :Animal, :Fungus, :Plant",
        "_:b1 :likes :rex",  # an anonymous individual's assertion
        ':hasPart some <b>Heart</b> & "soul" SubClassOf :Vertebrate',
    ]
    assert "No single subject" in subjects_shown(note)


OBJECT_PROPERTY = "ObjectProperty"
SYMMETRIC = [
    ("disjointWith", "Class", "DisjointWith"),
    ("equivalentClass", "Class", "EquivalentTo"),
    ("sameAs", "NamedIndividual", "SameAs"),
    ("differentFrom", "NamedIndividual", "DifferentFrom"),
    ("equivalentProperty", OBJECT_PROPERTY, "EquivalentTo"),
    ("propertyDisjointWith", OBJECT_PROPERTY, "DisjointWith"),
    ("inverseOf", OBJECT_PROPERTY, "InverseOf"),
]
"""Symmetric axioms between two: each's predicate, its members' type, and its keyword."""


def symmetric_triples(predicate: str, type_: str) -> bytes:
    """Return a symmetric axiom stated on Z about A, which sorts first, with their declarations."""
    declared = "".join(f"<{NS}{name}> {RDF_TYPE} <{OWL_NS}{type_}> .\n" for name in "AZ")
    return f"{declared}<{NS}Z> <{OWL_NS}{predicate}> <{NS}A> .\n".encode()


@pytest.mark.parametrize(("predicate", "type_", "keyword"), SYMMETRIC)
def test_symmetric_subject_first(jvm: None, predicate: str, type_: str, keyword: str) -> None:
    """Check that a symmetric axiom stated on Z, on A's Usage tab, is written with Z, its subject, first."""
    triples = symmetric_triples(predicate, type_)
    found, _ = usage_axioms.usage_axioms(triples, b"", f"{NS}A", {f"{NS}Z": 1})
    [axiom] = found[f"{NS}Z"]
    assert axiom.manchester == f"<{NS}Z> {keyword} <{NS}A>"
    split = axiom.subject_split(f"{NS}Z")
    assert split is not None
    assert (owl.manchester_text(split.keyword), owl.manchester_text(split.rest)) == (keyword, f"<{NS}A>")


async def test_symmetric_on_both_tabs(jvm: None, fuseki_url: str, settings: Settings) -> None:
    """Check `Z DisjointWith A`, stated on Z, on A's tabs: on its Usage tab under Z, Z first; on its Overview, as Z."""
    triples = symmetric_triples("disjointWith", "Class")
    async with loaded(fuseki_url, settings, {None: triples}, ()) as small:
        [usage] = await read_usages(small, f"{NS}A")
        [group] = (
            await read_usage_page(small, f"{NS}A", [usage], False, LocalRenderer(), max_bytes=CONSTRUCT_MAX_BYTES)
        ).groups
        fragment = await fetch_fragment(
            small.sparql, small.dataset, f"{NS}A", small.default_graphs, max_bytes=CONSTRUCT_MAX_BYTES
        )
    assert group.subject == f"{NS}Z"
    assert [axiom.manchester for axiom in group.axioms] == [f"<{NS}Z> DisjointWith <{NS}A>"]
    axioms = entity_axioms(fragment.ntriples, f"{NS}A")
    [section] = frame_groups(axioms, f"{NS}A", [], str)
    assert section.label == "Disjoint With"
    assert [owl.manchester_text(line.manchester_tokens()) for line in section.lines] == [f"<{NS}Z>"]


@pytest.mark.parametrize(("predicate", "label"), [("sameAs", "Same As"), ("differentFrom", "Different From")])
@pytest.mark.parametrize("link", ["property", "member"])
async def test_linked_anonymous_same_or_different(
    jvm: None, fuseki_url: str, settings: Settings, predicate: str, label: str, link: str
) -> None:
    """Check `_:x SameAs a`, `_:x` linked from elsewhere, on a's Overview, not its Usage tab, as an unlinked one is.

    `_:x` is linked as `b knows _:x`, or as a member of an n-ary `DifferentIndividuals`.
    """
    declared = "".join(f"<{NS}{name}> {RDF_TYPE} <{OWL_NS}NamedIndividual> .\n" for name in "ab")
    declared += f"<{NS}knows> {RDF_TYPE} <{OWL_NS}ObjectProperty> .\n"
    if link == "property":
        linked = f"<{NS}b> <{NS}knows> _:x .\n"
    else:
        linked = (
            f"_:d {RDF_TYPE} <{OWL_NS}AllDifferent> .\n_:d <{OWL_NS}distinctMembers> _:l .\n"
            f"_:l <{RDF}first> _:x .\n_:l <{RDF}rest> _:m .\n_:m <{RDF}first> <{NS}b> .\n_:m <{RDF}rest> <{RDF}nil> .\n"
        )
    triples = f"{declared}{linked}_:x <{OWL_NS}{predicate}> <{NS}a> .\n"
    async with loaded(fuseki_url, settings, {None: triples.encode()}, ()) as small:
        assert await read_usages(small, f"{NS}a") == []
        fragment = await fetch_fragment(
            small.sparql, small.dataset, f"{NS}a", small.default_graphs, max_bytes=CONSTRUCT_MAX_BYTES
        )
    axioms = entity_axioms(fragment.ntriples, f"{NS}a")
    sections = frame_groups(axioms, f"{NS}a", [], str, individual=True)
    shown = [
        (each.label, [unlabelled(owl.manchester_text(line.manchester_tokens())) for line in each.lines])
        for each in sections
    ]
    assert shown == [("Types", []), (label, ["_:"])]


async def test_closures_stop_at_anonymous_individuals(jvm: None, fuseki_url: str, settings: Settings) -> None:
    """Check that a class expression's closure doesn't bring the anonymous individuals in it's assertions onto a page.

    p's usages are a general class axiom, `(p value _:x) SubClassOf C`, and `_:w Type p value _:z`; `_:x DifferentFrom
    f` and `_:z Type D` are roots of their own, on f's Overview and D's Usage tab.
    """
    declared = f"<{NS}p> {RDF_TYPE} <{OWL_NS}ObjectProperty> .\n<{NS}f> {RDF_TYPE} <{OWL_NS}NamedIndividual> .\n"
    declared += "".join(f"<{NS}{name}> {RDF_TYPE} <{OWL_NS}Class> .\n" for name in "CD")

    def restriction(node: str, value: str) -> str:
        return "".join(
            f"{node} {predicate} {item} .\n"
            for predicate, item in [
                (RDF_TYPE, f"<{OWL_NS}Restriction>"),
                (f"<{OWL_NS}onProperty>", f"<{NS}p>"),
                (f"<{OWL_NS}hasValue>", value),
            ]
        )

    triples = (
        f"{declared}{restriction('_:r', '_:x')}_:r {SUBCLASS} <{NS}C> .\n_:x <{OWL_NS}differentFrom> <{NS}f> .\n"
        f"_:w {RDF_TYPE} _:e .\n{restriction('_:e', '_:z')}_:z {RDF_TYPE} <{NS}D> .\n"
    )
    async with loaded(fuseki_url, settings, {None: triples.encode()}, ()) as small:
        lines = await usage_lines(small, f"{NS}p")
    assert sorted(unlabelled(line) for line, _ in lines) == [
        f"<{NS}p> value _: SubClassOf <{NS}C>",
        f"_: Type <{NS}p> value _:",
    ]


async def test_anonymous_tagged_literal(jvm: None, fuseki_url: str, settings: Settings) -> None:
    """Check an anonymous individual's assertion with a language-tagged literal, found by its digest, on the tab."""
    triples = (
        f"<{NS}C> {RDF_TYPE} <{OWL_NS}Class> .\n<{NS}name> {RDF_TYPE} <{OWL_NS}DatatypeProperty> .\n"
        f'_:x {RDF_TYPE} <{NS}C> .\n_:x <{NS}name> "Colour"@en-GB .\n'
    )
    async with loaded(fuseki_url, settings, {None: triples.encode()}, ()) as small:
        lines = await usage_lines(small, f"{NS}name")
    assert [unlabelled(line) for line, _ in lines] == [f'_: <{NS}name> "Colour"@en-gb']


COPIED = (
    CLASSES
    + "".join(
        f"<{NS}{name}> {RDF_TYPE} <{OWL_NS}{kind}> .\n"
        for name, kind in [("p", "ObjectProperty"), ("note", "AnnotationProperty"), ("comment", "AnnotationProperty")]
    )
    + f"<{NS}A> {SUBCLASS} _:r1 .\n"
    + f"_:r1 {RDF_TYPE} <{OWL_NS}Restriction> .\n_:r1 <{OWL_NS}onProperty> <{NS}p> .\n"
    + f"_:r1 <{OWL_NS}someValuesFrom> <{NS}B> .\n"
    + f"_:ax {RDF_TYPE} <{OWL_NS}Axiom> .\n_:ax <{OWL_NS}annotatedSource> <{NS}A> .\n"
    + f"_:ax <{OWL_NS}annotatedProperty> {SUBCLASS} .\n_:ax <{OWL_NS}annotatedTarget> _:r2 .\n"
    + f"_:r2 {RDF_TYPE} <{OWL_NS}Restriction> .\n_:r2 <{OWL_NS}onProperty> <{NS}p> .\n"
    + f"_:r2 <{OWL_NS}someValuesFrom> <{NS}B> .\n"
    + f'_:ax <{NS}note> "copied" .\n'
    + f'<{NS}A> <{NS}comment> "colour"@en-GB .\n'
    + f"_:tag {RDF_TYPE} <{OWL_NS}Axiom> .\n_:tag <{OWL_NS}annotatedSource> <{NS}A> .\n"
    + f'_:tag <{OWL_NS}annotatedProperty> <{NS}comment> .\n_:tag <{OWL_NS}annotatedTarget> "colour"@en-GB .\n'
    + f'_:tag <{NS}note> "mixed case" .\n'
)
"""Hand-written, unlike the OWLAPI's: a reified axiom whose blank target is a copy of its axiom's restriction, not the
same node; and an annotated literal whose language tag isn't lowercase."""


async def test_copied_target(jvm: None, fuseki_url: str, settings: Settings) -> None:
    """Check that an axiom whose reification's blank target is a copy shows its annotations on both tabs, once.

    And that a literal with a mixed-case tag is matched by its digest.
    """
    note = [(f"{NS}note", "copied")]
    async with loaded(fuseki_url, settings, {None: COPIED.encode()}, ()) as small:
        assert await usage_lines(small, f"{NS}B") == [(f"<{NS}A> SubClassOf <{NS}p> some <{NS}B>", note)]
        [(_, tagged)] = await usage_lines(small, f"{NS}comment")
        fragment = await fetch_fragment(
            small.sparql, small.dataset, f"{NS}A", small.default_graphs, max_bytes=CONSTRUCT_MAX_BYTES
        )
    assert tagged == [(f"{NS}note", "mixed case")]
    axioms = entity_axioms(fragment.ntriples, f"{NS}A")
    [section] = frame_groups(axioms, f"{NS}A", [], str)
    assert [(owl.manchester_text(line.manchester_tokens()), list(line.annotations)) for line in section.lines] == [
        (f"<{NS}p> some <{NS}B>", [annotation for axiom in axioms for annotation in axiom.annotations])
    ]
    assert [annotation_pairs(axiom) for axiom in axioms] == [note]


@pytest.mark.parametrize("nested", ["cycle", "too-deep"])
async def test_nested_annotations(jvm: None, fuseki_url: str, settings: Settings, nested: str) -> None:
    """Check a line whose annotations nest in a cycle, or past `MAX_ANNOTATION_DEPTH`: pruned, and the axiom shown."""
    triples = CYCLE if nested == "cycle" else AXIOM + nested_chain(nesting.MAX_DEPTH + 10)
    async with loaded(fuseki_url, settings, {None: triples.encode()}, ()) as small:
        [group] = (
            await read_usage_page(
                small,
                f"{NS}B",
                await read_usages(small, f"{NS}B"),
                False,
                LocalRenderer(),
                max_bytes=CONSTRUCT_MAX_BYTES,
            )
        ).groups
    [axiom] = group.axioms
    assert axiom.without_annotations().manchester == f"<{NS}A> SubClassOf <{NS}B>"
    if nested == "cycle":
        assert axiom.annotations == (note("0", note("1", note("2"))),)
    else:
        assert depth(axiom.annotations) == nesting.MAX_ANNOTATION_DEPTH


def render_usage(tab: UsageTab, iri: str) -> str:
    """Return a page of the Usage tab as the template renders it, for the entity with this IRI."""
    return render_macro("usage.html", "usage_panel", tab, None, iri)


def test_highlight_and_columns_rendered() -> None:
    """Check that the entity is highlighted in the lines, also in their annotations, but not as a subject.

    A line in columns has its subject in text only screen readers read, not a link; one with no subject spans both.
    """
    a, z = (owl.Entity(kind=EntityKind.CLASS, iri=IRI(f"{NS}{name}")) for name in "AZ")
    note = owl.Entity(kind=EntityKind.ANNOTATION_PROPERTY, iri=IRI(f"{NS}note"))
    annotation = owl.Annotation(property=note, value=owl.IRIReference(iri=a.iri))
    aside = owl.Entity(kind=EntityKind.ANNOTATION_PROPERTY, iri=IRI(f"{NS}aside"))
    any_uri = owl.Annotation(property=aside, value=owl.Literal(lexical=a.iri, datatype=IRI(XSD_ANY_URI)))
    disjoint = owl.DisjointClasses(members=(z, a))
    annotated = owl.SubClassOf(sub=z, super=z, annotations=(annotation, any_uri))
    general = owl.SubClassOf(sub=owl.ObjectComplementOf(operand=a), super=z)
    links: dict[IRI, EntityLink] = {
        each: EntityLink(each, each.removeprefix(NS).lower(), f"/{each.removeprefix(NS)}") for each in (a.iri, z.iri)
    }
    tab = UsageTab(
        count=3,
        page=1,
        pages=1,
        groups=[
            UsageGroup(subject=IRI(a.iri), axioms=[owl.SubClassOf(sub=a, super=z)]),  # its own axiom: no mark
            UsageGroup(subject=IRI(z.iri), axioms=[disjoint, annotated]),
            UsageGroup(subject=None, axioms=[general]),
        ],
        links=links,
    )
    page = render_usage(tab, a.iri)
    mark = '<mark><a href="/A"><bdi>a</bdi></a></mark>'
    assert columns_shown(page) == [
        ("SubClassOf", "z"),
        ("DisjointWith", "a"),
        ("SubClassOf", "z"),
        "not (a) SubClassOf z",
    ]
    assert lines_shown(page) == ["a SubClassOf z", "z DisjointWith a", "z SubClassOf z", "not (a) SubClassOf z"]
    assert page.count(mark) == 3  # on Z's disjointness, its annotation, and the general class axiom
    assert "<mark>" not in "".join(re.findall(r"<dt>.*?</dt>", page, re.DOTALL))
    assert '<span class="visually-hidden"><bdi>a</bdi> </span>' in page
    # An xsd:anyURI literal of the entity's IRI is a link to its page, but no reference to it, so not marked (P-58).
    aside_shown = f'<code dir="ltr">{NS}aside</code>: <a href="/A"><bdi>a</bdi></a>'
    assert boxed(aside_shown, f'<code dir="ltr">{NS}note</code>: {mark}') in page


def test_broken_lines_rendered() -> None:
    """Check that a long axiom breaks across lines in its column, or across both, its annotations on its last line."""
    a, z = (owl.Entity(kind=EntityKind.CLASS, iri=IRI(f"{NS}{name}")) for name in "AZ")
    p = owl.Entity(kind=EntityKind.OBJECT_PROPERTY, iri=IRI(f"{NS}p"))
    note = owl.Entity(kind=EntityKind.ANNOTATION_PROPERTY, iri=IRI(f"{NS}note"))
    long = owl.ObjectSomeValuesFrom(
        property=p, filler=owl.ObjectIntersectionOf(operands=(z, owl.ObjectSomeValuesFrom(property=p, filler=a)))
    )
    annotation = owl.Annotation(property=note, value=owl.IRIReference(iri=z.iri))
    tab = UsageTab(
        count=2,
        page=1,
        pages=1,
        groups=[
            UsageGroup(subject=IRI(z.iri), axioms=[owl.SubClassOf(sub=z, super=long, annotations=(annotation,))]),
            UsageGroup(subject=None, axioms=[owl.SubClassOf(sub=long, super=z)]),
        ],
        links={},
    )
    page = render_usage(tab, a.iri)
    line = '<span class="axiom-line" style="--depth: {}">{}</span>'.format
    code = '<code dir="ltr">&lt;{}&gt;</code>'.format
    p_code, z_code, a_mark = code(f"{NS}p"), code(f"{NS}Z"), f"<mark>{code(f'{NS}A')}</mark>"
    some, and_ = '<span class="constructor">some</span>', '<span class="constructor">and</span>'
    inner = f"{z_code} {and_} ({p_code} {some} {a_mark}))"
    # In columns: the right side alone is broken, the annotations on its last line.
    columns = page.split('<span class="usage-axiom">')[1].split("</dd>")[0]
    assert columns.startswith(f'<span class="axiom-lines">{line(0, f"{p_code} {some} (")}\n')
    last = columns.split('<span class="axiom-line" style="--depth: ')[-1]
    assert last.startswith(f'1">{inner} <span class="axiom-annotations">')
    # Across both columns: the keyword starts its own line, after the broken subclass.
    assert (
        f'<span class="usage-axiom"><span class="axiom-lines">{line(0, f"{p_code} {some} (")}\n{line(1, inner)}'
        f"\n{line(0, f'<span class="keyword">SubClassOf</span> {z_code}')}</span></span>"
    ) in page


def test_highlight(client: TestClient) -> None:
    """Check that the entity is highlighted in its Usage tab's axioms, but not as a subject.

    `tests/test_axioms.py`'s `test_page` checks the Overview's.
    """
    mark = '<mark><a href="/axioms#Dog"><bdi>http://example.org/axioms#Dog</bdi></a></mark>'
    dog = panel(client, "Dog").text
    assert dog.count(mark) == 4  # once in each line but the SWRL rule's, in functional syntax, as text
    assert "<mark>" not in "".join(re.findall(r"<dt>.*?</dt>", dog, re.DOTALL))
    mineral = panel(client, "Mineral").text  # in an n-ary axiom's annotations
    assert mark.replace("Dog", "Mineral") in mineral.split(ANNOTATIONS)[1]
    note = panel(client, "note").text  # as an annotation's property, in each box it names
    property_ = f'<mark><a href="/axioms#note"><bdi>{NS}note</bdi></a></mark>'
    marked = f'<span class="visually-hidden">[</span><span class="annotation-property">{property_}</span>:'
    assert note.count(marked) == len(annotations_shown(note))


def test_table_failure(client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """Check that a usage table that fails to read fails only the tab's content, with a message, and is logged."""

    async def fail(*args: object) -> None:
        raise sqlite3.DatabaseError("disk gone")

    monkeypatch.setattr(browl.usage_tab, "read_table_page", fail)
    page = panel(client, "Animal").text
    assert MESSAGE in page
    assert "Couldn't read the usage table for http://example.org/axioms#Animal" in caplog.text


async def test_missing_value(store: UsageStore, caplog: pytest.LogCaptureFixture) -> None:
    """Check that a property's usage past its subject's values, which can't happen, is logged and left out."""
    usage = Usage(UsageSource.PREDICATE, IRI(f"{NS}Cat"), index=5)
    [group] = (
        await read_usage_page(store, f"{NS}remark", [usage], False, LocalRenderer(), max_bytes=CONSTRUCT_MAX_BYTES)
    ).groups
    assert group.axioms == []
    assert f"No value 5 of {NS}remark for {NS}Cat" in caplog.text


@pytest.mark.parametrize("separator", [" ", "\t"], ids=["spaces", "tabs"])
def test_without_individuals(separator: str) -> None:
    """Check that an anonymous individual's triples are dropped, and a class expression's kept, however spaced.

    A literal's non-ASCII characters, and U+2028, which Python's `str.splitlines` takes for a line break, come through.
    """
    owl = "http://www.w3.org/2002/07/owl#"
    lines = [
        f"<{NS}A> <{owl}equivalentClass> _:r .",
        f"_:r <{RDF}type> <{owl}Restriction> .",
        f'_:r <{NS}note> "caf\u00e9\u2028x" .',
        f"_:r <{owl}hasValue> _:i .",
        f'_:i <{NS}name> "caf\u00e9\u2028y" .',
    ]
    ntriples = "".join(f"{line.replace(' ', separator)}\n" for line in lines).encode()
    kept = "".join(f"{line.replace(' ', separator)}\n" for line in lines[:4]).encode()
    assert browl.usage_tab._without_individuals(ntriples) == kept
