"""Tests for the loading stage: a new TDB2 store per load, Fuseki switched to it, and its triples counted (A-4)."""

import asyncio
import gzip
import hashlib
from collections.abc import AsyncIterator, Callable
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import httpx2
import pytest

import browl.fuseki
import browl.imports
import browl.loading
from browl import derived
from browl.derived import read_meta
from browl.download import kept_hashes
from browl.enums import JobStage, SiteState
from browl.fuseki import UNION_GRAPHS, FusekiAdmin, FusekiAdminError, FusekiClient, SparqlError, dataset_graphs
from browl.jobs import JobContext
from browl.jobtypes import ImportResult, StageError
from browl.loading import LoaderProgress, count_store, dataset_name, loading_stage, remove_other_stores, store_path
from browl.precache.keys import build_keys
from browl.precache.stage import HOOKS
from browl.process import Completed
from browl.rdf import IRI
from browl.settings import Settings
from tests.conftest import DATA, find_robot_jar
from tests.helpers import StaticServer, TestClient, count_of, fresh_generation, make_app, make_settings, named, turtle

pytestmark = pytest.mark.anyio

EX = "http://example.org/"
COUNT = "SELECT (COUNT(*) AS ?n) WHERE { ?s ?p ?o }"


@pytest.fixture
def settings(data_dir: Path, fuseki_url: str, fuseki_base: Path, jena_home: Path) -> Settings:
    """Return settings for the tests' Fuseki, its base directory, and Jena's tools."""
    return make_settings({"FUSEKI_URL": fuseki_url, "FUSEKI_BASE": str(fuseki_base), "JENA_HOME": str(jena_home)})


@pytest.fixture
async def http(fuseki_url: str) -> AsyncIterator[httpx2.AsyncClient]:
    """Yield an HTTP client for the tests' Fuseki."""
    async with httpx2.AsyncClient(base_url=fuseki_url) as client:
        yield client


def job(
    settings: Settings, generation: int, ontology: str, imports: dict[str, str] | None = None, *, gzipped: bool = False
) -> JobContext:
    """Return a job's context with an uploaded ontology and fetched imports, as the earlier stages leave it.

    If `gzipped`, the upload and the imports are stored gzipped (`ontology.ttl.gz`, `imports/0.ttl.gz`).

    A load leaves its dataset in the session's Fuseki, so each test takes its generations from `fresh_generation`
    (#205).
    """
    directory = settings.data_dir / "uploads" / str(generation)
    (directory / "imports").mkdir(parents=True)
    suffix = ".ttl.gz" if gzipped else ".ttl"

    def write(path: Path, content: str) -> Path:
        path.write_bytes(gzip.compress(content.encode()) if gzipped else content.encode())
        return path

    upload = write(directory / f"ontology{suffix}", ontology)
    context = JobContext(generation, settings, upload=upload)
    for number, (iri, content) in enumerate((imports or {}).items()):
        path = write(directory / "imports" / f"{number}{suffix}", content)
        context.imports.append(ImportResult(iri))
        context.import_files[iri] = path
    context.imports.append(ImportResult("file:///x", reason="only http and https imports are fetched"))
    return context


async def count(http: httpx2.AsyncClient, dataset: str, default_graphs: tuple[IRI, ...] = ()) -> int:
    """Return how many triples a query with these default graphs sees."""
    return count_of(await FusekiClient(http).select(dataset, named(COUNT), default_graphs=default_graphs))


async def browl_datasets(http: httpx2.AsyncClient) -> list[str]:
    """Return the registered datasets that loads make."""
    return sorted(name for name in await FusekiAdmin(http).datasets() if name.startswith("gen-"))


@pytest.mark.parametrize("gzipped", [False, True], ids=["plain", "gzipped"])
async def test_load_and_replace(settings: Settings, http: httpx2.AsyncClient, gzipped: bool) -> None:
    """Check a first load and its replacement, and the graphs: the ontology's, and each import's, gzipped or not.

    `UNION_GRAPHS` merges them as a set. The replacement leaves the previous dataset, which `remove_other_stores` then
    removes with its store.
    """
    ontology = f"@prefix ex: <{EX}> .\n<{EX}a> <{EX}p> <{EX}b> .\n<{EX}b> <{EX}p> <{EX}c> .\n"
    imported = f"<{EX}a> <{EX}p> <{EX}b> .\n<{EX}x> <{EX}p> <{EX}y> .\n"  # one triple the ontology also states
    old, new = fresh_generation(), fresh_generation()
    first = job(settings, old, ontology, {f"{EX}imported": imported}, gzipped=gzipped)
    reports: list[tuple[str, float | None]] = []
    first.on_progress = lambda detail, fraction, iri: reports.append((detail, fraction))
    assert first.ontology is not None
    first.triple_counts = {first.ontology: 2}
    await loading_stage(first, http)
    assert reports[0] == ("Ontology: adding triples", 0.0)  # of a total the imports stage counted
    assert ("Import 1 of 1: adding triples", None) in reports  # of none
    assert ("Ontology: writing the primary index", None) in reports
    assert [detail for detail, _ in reports[-3:]] == [
        "Counting the new store's triples",
        "Opening the new store in Fuseki",
        "Counting the triples Fuseki serves",
    ]
    assert first.triples == 2
    assert first.prefixes == {"ex": EX}  # read here, so the job state stores them before pre-caching (S2)
    assert first.imports == [
        ImportResult(f"{EX}imported", triples=2),
        ImportResult("file:///x", reason="only http and https imports are fetched"),
    ]
    assert dataset_name(old) in await browl_datasets(http)
    assert await count(http, dataset_name(old)) == 2
    assert await count(http, dataset_name(old), dataset_graphs(True)) == 3
    assert dataset_graphs(False) == ()
    assert dataset_graphs(True) == UNION_GRAPHS

    second = job(settings, new, f"<{EX}z> <{EX}p> <{EX}z> .\n")
    await loading_stage(second, http)
    assert second.triples == 1
    assert await count(http, dataset_name(old)) == 2  # still served
    await remove_other_stores(settings, FusekiAdmin(http), {new})
    assert await browl_datasets(http) == [dataset_name(new)]
    assert not store_path(settings, old).exists()
    assert await count(http, dataset_name(new)) == 1


async def test_loader_failure(settings: Settings, http: httpx2.AsyncClient) -> None:
    """Check that a failed load registers nothing and leaves no store behind."""
    generation = fresh_generation()
    context = job(settings, generation, "not Turtle\n")
    with pytest.raises(StageError, match=r"^tdb2.tdbloader failed \(exit status \d+\):\n"):
        await loading_stage(context, http)
    assert dataset_name(generation) not in await browl_datasets(http)
    assert not store_path(settings, generation).exists()


async def test_symlink_refused(settings: Settings, http: httpx2.AsyncClient, tmp_path: Path) -> None:
    """Check that a file that leads off the jobs volume, as a compromised sandbox could plant, isn't loaded."""
    generation = fresh_generation()
    context = job(settings, generation, f"<{EX}a> <{EX}p> <{EX}b> .\n", {f"{EX}i": ""})
    [path] = context.import_files.values()
    path.unlink()
    (tmp_path / "secret.ttl").write_text(f"<{EX}s> <{EX}p> <{EX}b> .\n")
    path.symlink_to(tmp_path / "secret.ttl")
    with pytest.raises(StageError, match=r"^0.ttl is a symlink, not a regular file$"):
        await loading_stage(context, http)
    assert dataset_name(generation) not in await browl_datasets(http)


async def test_count_mismatch(settings: Settings, http: httpx2.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that the load fails, and the new dataset is removed, if Fuseki serves other counts than the store holds."""

    async def wrong(*args: object) -> dict[str | None, int]:
        return {None: 99}

    monkeypatch.setattr(browl.loading, "count_store", wrong)
    generation = fresh_generation()
    context = job(settings, generation, f"<{EX}a> <{EX}p> <{EX}b> .\n")
    with pytest.raises(
        StageError, match=r"^Fuseki serves 1 triples in 1 graphs .* which holds 99 triples in 1 graphs$"
    ):
        await loading_stage(context, http)
    assert dataset_name(generation) not in await browl_datasets(http)
    assert not store_path(settings, generation).exists()


@pytest.mark.parametrize(
    ("error", "raised", "match"),
    [
        (asyncio.CancelledError(), asyncio.CancelledError, None),
        (SparqlError("boom"), StageError, r"^counting the new store's triples through Fuseki failed: boom$"),
    ],
)
async def test_count_through_fuseki_fails(
    settings: Settings,
    http: httpx2.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    error: BaseException,
    raised: type[BaseException],
    match: str | None,
) -> None:
    """Check that a load cancelled or failing once Fuseki has opened the new store removes it, dataset and store."""

    async def fail(*args: object) -> dict[str | None, int]:
        raise error

    monkeypatch.setattr(browl.loading, "count_fuseki", fail)
    generation = fresh_generation()
    context = job(settings, generation, f"<{EX}a> <{EX}p> <{EX}b> .\n")
    with pytest.raises(raised, match=match):
        await loading_stage(context, http)
    assert dataset_name(generation) not in await browl_datasets(http)
    assert not store_path(settings, generation).exists()


async def test_registration_fails(
    settings: Settings, http: httpx2.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Check that a registration failing after Fuseki opened the store, as on a timeout, removes it through Fuseki."""
    add = FusekiAdmin.add

    async def add_then_fail(self: FusekiAdmin, name: str) -> None:
        await add(self, name)
        raise FusekiAdminError("Fuseki HTTP request POST /$/datasets timed out after 120 s")

    monkeypatch.setattr(FusekiAdmin, "add", add_then_fail)
    generation = fresh_generation()
    context = job(settings, generation, f"<{EX}a> <{EX}p> <{EX}b> .\n")
    with pytest.raises(StageError, match=r"^Fuseki HTTP request POST /\$/datasets timed out after 120 s$"):
        await loading_stage(context, http)
    assert dataset_name(generation) not in await browl_datasets(http)
    assert not store_path(settings, generation).exists()


async def test_old_dataset_kept_on_failure(
    settings: Settings, http: httpx2.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Check that failing to remove one old dataset fails nothing, and doesn't keep the others."""
    remove = FusekiAdmin.remove

    kept, replaced, latest = fresh_generation(), fresh_generation(), fresh_generation()

    async def remove_but_kept(self: FusekiAdmin, name: str) -> None:
        if name == dataset_name(kept):
            raise FusekiAdminError("boom")
        await remove(self, name)

    await loading_stage(job(settings, kept, f"<{EX}a> <{EX}p> <{EX}b> .\n"), http)
    monkeypatch.setattr(FusekiAdmin, "remove", remove_but_kept)
    for generation in (replaced, latest):
        await loading_stage(job(settings, generation, f"<{EX}a> <{EX}p> <{EX}b> .\n"), http)
    await remove_other_stores(settings, FusekiAdmin(http), {latest})
    assert await browl_datasets(http) == [dataset_name(kept), dataset_name(latest)]
    assert store_path(settings, kept).is_dir()  # Fuseki still has it open
    monkeypatch.undo()
    await remove_other_stores(settings, FusekiAdmin(http), {latest})  # the next run
    assert await browl_datasets(http) == [dataset_name(latest)]


async def test_stale_store_removed(settings: Settings, http: httpx2.AsyncClient) -> None:
    """Check that a store left by a load that stopped, which no dataset uses, is deleted, and a load's own is kept."""
    stale = store_path(settings, fresh_generation())
    stale.mkdir(parents=True)
    (stale / "junk").write_text("x")
    generation = fresh_generation()
    await loading_stage(job(settings, generation, f"<{EX}a> <{EX}p> <{EX}b> .\n"), http)
    await remove_other_stores(settings, FusekiAdmin(http), {generation})
    assert not stale.exists()
    assert store_path(settings, generation).is_dir()


async def test_same_name_replaced(settings: Settings, http: httpx2.AsyncClient, tmp_path: Path) -> None:
    """Check that a dataset already registered by the new one's name, as after the job state was reset, is replaced."""
    generation = fresh_generation()
    await loading_stage(job(settings, generation, f"<{EX}a> <{EX}p> <{EX}b> .\n"), http)
    again = settings.model_copy(update={"data_dir": tmp_path / "reset"})
    context = job(again, generation, f"<{EX}a> <{EX}p> <{EX}b> .\n<{EX}c> <{EX}p> <{EX}d> .\n")
    await loading_stage(context, http)
    assert dataset_name(generation) in await browl_datasets(http)
    assert await count(http, dataset_name(generation)) == 2


async def test_store_in_the_way_removed(settings: Settings, http: httpx2.AsyncClient, tmp_path: Path) -> None:
    """Check that a store left where the new one goes, which no dataset uses, is deleted, not added to."""
    generation = fresh_generation()
    other = tmp_path / "other.ttl"
    other.write_text(f"<{EX}c> <{EX}p> <{EX}d> .\n")
    await browl.loading.load_file(settings, store_path(settings, generation), other)
    await loading_stage(job(settings, generation, f"<{EX}a> <{EX}p> <{EX}b> .\n"), http)
    assert await count(http, dataset_name(generation)) == 1


async def test_nothing_to_load(settings: Settings, http: httpx2.AsyncClient) -> None:
    """Check that a job with nothing uploaded loads nothing."""
    context = JobContext(fresh_generation(), settings)
    await loading_stage(context, http)
    assert context.triples is None


@pytest.mark.parametrize(
    ("output", "match"),
    [
        (b"", r"^tdb2.tdbquery printed no result$"),
        (b"?g\t?n\n\xff\n", r"^tdb2.tdbquery's result isn't UTF-8: "),
        (b"g\tn\n", r"^tdb2.tdbquery's result is malformed: not a SPARQL TSV header"),
        (b"?g\t?n\n<urn:g>\n", r"^tdb2.tdbquery's result is malformed: expected 2 cells, got 1"),
        (b"?n\n1\n", r"^a triple count's row has 1 cells, not 2$"),
        (b'?g\t?n\n<urn:g>\t"x"\n', r"^a triple count isn't a number: "),
    ],
)
async def test_malformed_count(
    data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, output: bytes, match: str
) -> None:
    """Check that `tdb2.tdbquery` output that isn't a count's TSV result fails the stage, saying why."""

    async def run_process(*args: object, on_stdout: Callable[[bytes], None], **kwargs: object) -> Completed:
        on_stdout(output)
        return Completed(0)

    monkeypatch.setattr(browl.loading, "run_process", run_process)
    with pytest.raises(StageError, match=match):
        await count_store(make_settings(), tmp_path)


async def test_count_line_separator(data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that only a line feed ends a row of `tdb2.tdbquery`'s output, not U+2028, which a graph's IRI may hold."""

    async def run_process(*args: object, on_stdout: Callable[[bytes], None], **kwargs: object) -> Completed:
        on_stdout("?g\t?n\n\t1\n<urn:g\u2028h>\t2\n".encode())
        return Completed(0)

    monkeypatch.setattr(browl.loading, "run_process", run_process)
    assert await count_store(make_settings(), tmp_path) == {None: 1, "urn:g\u2028h": 2}


@pytest.mark.parametrize(
    ("completed", "match"),
    [
        (Completed(None, timed_out=True), r"^time limit: tdb2.tdbloader took longer than 14400 s$"),
        (
            Completed(None, out_of_space=True),
            r"^disk space: a volume fell below [\d,]+ bytes free while tdb2.tdbloader",
        ),
        (Completed(1, tail=("boom",)), r"^tdb2.tdbloader failed \(exit status 1\):\nboom$"),
    ],
)
async def test_loader_limits(
    data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, completed: Completed, match: str
) -> None:
    """Check that a loader stopped at a limit fails the stage saying which, and that it watches both volumes."""
    settings = make_settings({"FUSEKI_BASE": str(tmp_path / "fuseki")})
    watched: list[object] = []

    async def run_process(*args: object, watch: list[Path], **kwargs: object) -> Completed:
        watched.extend(watch)
        return completed

    monkeypatch.setattr(browl.loading, "run_process", run_process)
    with pytest.raises(StageError, match=match):
        await browl.loading.load_file(settings, tmp_path, tmp_path / "o.ttl")
    assert watched == [settings.data_dir, settings.fuseki_base]


async def test_admin_errors() -> None:
    """Check that the admin client's failures say what failed."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.method == "GET":
            return httpx2.Response(200, json={"unexpected": []})
        return httpx2.Response(500, text="boom")

    async with httpx2.AsyncClient(base_url="http://fuseki", transport=httpx2.MockTransport(handler)) as client:
        admin = FusekiAdmin(client)
        with pytest.raises(FusekiAdminError, match="malformed"):
            await admin.datasets()
        with pytest.raises(FusekiAdminError, match=r"POST /\$/datasets answered 500: boom"):
            await admin.add("gen-1")
        with pytest.raises(ValueError, match="not a dataset name"):
            await admin.remove("../x")


async def test_admin_timeouts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that admin calls get `ADMIN_TIMEOUT_S` for each phase, not the client's default, and say how they fail."""
    timeouts: list[dict[str, float]] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        timeouts.append(request.extensions["timeout"])
        if request.method == "DELETE":
            raise httpx2.ConnectError("refused")
        await asyncio.sleep(1)
        return httpx2.Response(200)

    monkeypatch.setattr(browl.fuseki, "ADMIN_TIMEOUT_S", 0.1)
    transport = httpx2.MockTransport(handler)
    async with httpx2.AsyncClient(base_url="http://fuseki", transport=transport, timeout=5.0) as client:
        admin = FusekiAdmin(client)
        with pytest.raises(FusekiAdminError, match=r"^Fuseki HTTP request POST /\$/datasets timed out after 0.1 s$"):
            await admin.add("gen-1")
        with pytest.raises(
            FusekiAdminError, match=r"^Fuseki HTTP request DELETE /\$/datasets/gen-1 failed: ConnectError"
        ):
            await admin.remove("gen-1")
    assert timeouts == [dict.fromkeys(("connect", "read", "write", "pool"), 0.1)] * 2


def test_app_loads_and_restarts(
    settings: Settings, site: StaticServer, monkeypatch: pytest.MonkeyPatch, fuseki_url: str, fuseki_base: Path
) -> None:
    """Check an upload end to end, with nested imports and one that can't be fetched, then a restart.

    The restarted app serves the same store, and reuses the derived database, without loading or building anything.
    """
    monkeypatch.setattr(browl.imports, "is_public", lambda address: True)  # the imports are on the local server
    nested = site.page("/n.ttl", turtle(site.url + "/n.ttl", extra=f"<{EX}n> <{EX}p> <{EX}n> ."))
    direct = site.page("/d.ttl", turtle(site.url + "/d.ttl", nested))
    missing = site.url + "/missing.ttl"
    overrides = {"FUSEKI_URL": fuseki_url, "FUSEKI_BASE": str(fuseki_base), "JENA_HOME": str(settings.jena_home)}
    app = make_app(real_stages=True, settings=overrides)
    with TestClient(app) as client:
        files = {"ontology": ("o.ttl", turtle(f"{EX}o", direct, missing).encode())}
        assert client.post("/_browl/admin/upload", data={"reasoner": "none"}, files=files).status_code == 200
        client.call(app.state.jobs.wait)
        state = app.state.jobs.state
        assert (state.stage, state.reason) == (JobStage.READY, None)
        assert state.triples == 3
        assert [(result.iri, result.dropped, result.triples) for result in state.imports] == [
            (direct, False, 2),
            (missing, True, None),
            (nested, False, 2),
        ]
        generation = state.ready_generation
        assert "couldn't be loaded" in client.get("/_browl/admin/status").text
        with closing(derived.connect(settings.data_dir, generation, build_keys(settings, HOOKS))) as connection:
            assert read_meta(connection).ontology_iri == f"{EX}o"

        async def datasets() -> list[str]:
            async with httpx2.AsyncClient(base_url=fuseki_url) as http:
                return await browl_datasets(http)

        before = client.call(datasets)
    store = store_path(settings, generation)
    modified = store.stat().st_mtime_ns
    built = derived.derived_path(settings.data_dir, generation).stat().st_mtime_ns

    restarted = make_app(real_stages=True, settings=overrides)
    with TestClient(restarted) as client:
        assert restarted.state.jobs.state.ready_generation == generation
        assert restarted.state.jobs.state.site == SiteState.AVAILABLE
        assert client.call(datasets) == before == [dataset_name(generation)]
        assert store.stat().st_mtime_ns == modified
        assert derived.derived_path(settings.data_dir, generation).stat().st_mtime_ns == built  # reused, not rebuilt

        async def served() -> int:
            async with httpx2.AsyncClient(base_url=fuseki_url) as http:
                return await count(http, dataset_name(generation), UNION_GRAPHS)

        assert client.call(served) == 3 + 2 + 2


@pytest.mark.parametrize(
    ("name", "content", "triples"),
    [
        pytest.param(
            "o.ofn",
            f"Prefix(:=<{EX}>)\nPrefix(ex:=<{EX}>)\nOntology(<{EX}o>\n"
            "Declaration(Class(:A))\nDeclaration(Class(:B))\nSubClassOf(:A :B)\n)\n",
            4,
            id="ofn",
        ),
        pytest.param(
            "o.owl",
            f'<rdf:RDF xmlns:ex="{EX}" xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" '
            'xmlns:rdfs="http://www.w3.org/2000/01/rdf-schema#" xmlns:owl="http://www.w3.org/2002/07/owl#">'
            f'<owl:Ontology rdf:about="{EX}o"/><rdf:Description rdf:about="{EX}A">'
            f'<rdfs:subClassOf rdf:resource="{EX}B"/></rdf:Description></rdf:RDF>',
            2,
            id="rdf-xml",
        ),
        pytest.param(
            "o.ttl.gz",
            f"@prefix ex: <{EX}> .\n@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .\n"
            "ex:o a <http://www.w3.org/2002/07/owl#Ontology> .\nex:A rdfs:subClassOf ex:B .\n",
            2,
            id="ttl-gzipped",
        ),
        pytest.param(
            "o.ofn.gz",
            f"Prefix(:=<{EX}>)\nPrefix(ex:=<{EX}>)\nOntology(<{EX}o>\n"
            "Declaration(Class(:A))\nDeclaration(Class(:B))\nSubClassOf(:A :B)\n)\n",
            4,
            id="ofn-gzipped",
        ),
        pytest.param(
            "o.owl.gz",
            f'<rdf:RDF xmlns:ex="{EX}" xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" '
            'xmlns:rdfs="http://www.w3.org/2000/01/rdf-schema#" xmlns:owl="http://www.w3.org/2002/07/owl#">'
            f'<owl:Ontology rdf:about="{EX}o"/><rdf:Description rdf:about="{EX}A">'
            f'<rdfs:subClassOf rdf:resource="{EX}B"/></rdf:Description></rdf:RDF>',
            2,
            id="rdf-xml-gzipped",
        ),
    ],
)
def test_app_loads_each_syntax(
    java: None,
    settings: Settings,
    fuseki_url: str,
    fuseki_base: Path,
    name: str,
    content: str,
    triples: int,
) -> None:
    """Check that OFN (converted to Turtle) and RDF/XML uploads, gzipped or not, and gzipped Turtle, load unreasoned.

    Their prefixes are read, from the converted Turtle for OFN (S4), and give the entities' CURIEs. The OFN lister's JVM
    needs Java 21 (`JAVA_HOME`), as `java` finds it; both cases use it, since a fixture can't be added for one.
    """
    overrides = {
        "FUSEKI_URL": fuseki_url,
        "FUSEKI_BASE": str(fuseki_base),
        "JENA_HOME": str(settings.jena_home),
        "ROBOT_JAR": str(find_robot_jar()),
    }
    app = make_app(real_stages=True, settings=overrides)
    with TestClient(app) as client:
        data = content.encode()
        gzipped = name.endswith(".gz")
        uploaded = gzip.compress(data) if gzipped else data
        files = {"ontology": (name, uploaded)}
        assert client.post("/_browl/admin/upload", data={"reasoner": "none"}, files=files).status_code == 200
        client.call(app.state.jobs.wait)
        # The upload is served as uploaded (U-37), and an OFN one's Turtle is offered too, each with the SHA-256 of
        # its bytes, which its `ETag` is (`If-None-Match` then gets 304).
        identity = {"Accept-Encoding": "identity"}  # the test client accepts gzip, which would add `+gzip` to the tag
        download = client.get(f"/_browl/download/served{'.gz' if gzipped else ''}", headers=identity)
        assert download.content == uploaded
        assert download.headers["etag"] == f'"{hashlib.sha256(uploaded).hexdigest()}"'
        offered = client.get("/_browl/api/v1/ontology").json()["downloads"]
        versions = [each["version"] for each in offered]
        assert versions == (["uploaded", "uploaded-turtle"] if ".ofn" in name else ["uploaded"])
        assert offered[0]["sha256"] == hashlib.sha256(data).hexdigest()
        assert offered[0]["gzip_sha256"] == (hashlib.sha256(uploaded).hexdigest() if gzipped else None)
        if ".ofn" in name:
            turtle = client.get("/_browl/download/uploaded-turtle", headers=identity)
            assert b"ex:A" in turtle.content
            assert offered[1]["sha256"] == hashlib.sha256(turtle.content).hexdigest()
            assert turtle.headers["etag"] == f'"{offered[1]["sha256"]}"'
            headers = {**identity, "If-None-Match": turtle.headers["etag"]}
            assert client.get("/_browl/download/uploaded-turtle", headers=headers).status_code == 304
    state = app.state.jobs.state
    assert (state.stage, state.reason, state.triples) == (JobStage.READY, None, triples)
    assert kept_hashes(settings.data_dir, replace(state, sha256={}, single_gzip_member=False)) == state  # as a restart
    assert state.prefixes["ex"] == EX
    assert state.ready_generation is not None
    with closing(derived.connect(settings.data_dir, state.ready_generation, build_keys(settings, HOOKS))) as connection:
        assert connection.execute("SELECT curie FROM entity WHERE iri = ?", (f"{EX}o",)).fetchone() == ("ex:o",)


def test_app_reasons_gzipped_upload(java: None, settings: Settings, fuseki_url: str, fuseki_base: Path) -> None:
    """Check that a gzipped Turtle upload with a relative import loads reasoned with ELK, as a plain one would.

    The relative import is dropped, and ROBOT reasons over the upload decompressed beside it, which it then deletes.
    """
    overrides = {
        "FUSEKI_URL": fuseki_url,
        "FUSEKI_BASE": str(fuseki_base),
        "JENA_HOME": str(settings.jena_home),
        "ROBOT_JAR": str(find_robot_jar()),
    }
    content = (
        f"@prefix ex: <{EX}> .\n@prefix owl: <http://www.w3.org/2002/07/owl#> .\n"
        "@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .\n"
        "ex:o a owl:Ontology ; owl:imports <dep.ttl> .\n"
        "ex:A a owl:Class ; rdfs:subClassOf ex:B .\nex:B a owl:Class ; rdfs:subClassOf ex:C .\nex:C a owl:Class .\n"
    )
    app = make_app(real_stages=True, settings=overrides)
    with TestClient(app) as client:
        uploaded = gzip.compress(content.encode())
        files = {"ontology": ("o.ttl.gz", uploaded)}
        assert client.post("/_browl/admin/upload", data={"reasoner": "elk"}, files=files).status_code == 200
        client.call(app.state.jobs.wait)
        # The reasoned ontology is served (U-37), and the upload offered as uploaded.
        reasoned = settings.data_dir / "uploads" / str(app.state.jobs.state.ready_generation) / "reasoned.ttl"
        identity = {"Accept-Encoding": "identity"}  # not gzipped, which would keep a gzipped copy in the directory
        assert client.get("/_browl/download/served", headers=identity).content == reasoned.read_bytes()
        assert client.get("/_browl/download/uploaded.gz").content == uploaded
        downloads = client.get("/_browl/api/v1/ontology").json()["downloads"]
        assert [(each["version"], each["served"]) for each in downloads] == [("reasoned", True), ("uploaded", False)]
        # Each with the SHA-256 the load recorded: the reasoned ontology's, and the upload's, decompressed and stored.
        assert [(each["sha256"], each["gzip_sha256"]) for each in downloads] == [
            (hashlib.sha256(reasoned.read_bytes()).hexdigest(), None),
            (hashlib.sha256(content.encode()).hexdigest(), hashlib.sha256(uploaded).hexdigest()),
        ]
    state = app.state.jobs.state
    assert (state.stage, state.reason) == (JobStage.READY, None)
    assert kept_hashes(settings.data_dir, replace(state, sha256={}, single_gzip_member=False)) == state
    assert [result.dropped for result in state.imports] == [True]
    assert state.ready_generation is not None
    directory = settings.data_dir / "uploads" / str(state.ready_generation)
    assert {path.name for path in directory.iterdir()} == {"catalog.xml", "imports", "ontology.ttl.gz", "reasoned.ttl"}
    with closing(derived.connect(settings.data_dir, state.ready_generation, build_keys(settings, HOOKS))) as connection:
        assert connection.execute("SELECT curie FROM entity WHERE iri = ?", (f"{EX}A",)).fetchone() == ("ex:A",)


def test_app_failed_load(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, fuseki_url: str, fuseki_base: Path
) -> None:
    """Check that a load that fails records the stage and reason, and the site then serves "not available"."""

    async def wrong(*args: object) -> dict[str | None, int]:
        return {None: 99}

    monkeypatch.setattr(browl.loading, "count_store", wrong)
    overrides = {"FUSEKI_URL": fuseki_url, "FUSEKI_BASE": str(fuseki_base), "JENA_HOME": str(settings.jena_home)}
    app = make_app(real_stages=True, settings=overrides)
    with TestClient(app) as client:
        files = {"ontology": ("o.ttl", f"<{EX}a> <{EX}p> <{EX}b> .\n".encode())}
        client.post("/_browl/admin/upload", data={"reasoner": "none"}, files=files)
        client.call(app.state.jobs.wait)
        state = app.state.jobs.state
        assert state.failed_stage == JobStage.LOADING
        assert state.reason is not None and state.reason.startswith("Fuseki serves")
        assert client.get("/anything").status_code == 503


def test_app_replaces_ontology(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, fuseki_url: str, fuseki_base: Path
) -> None:
    """Check that an ontology is served from its store while another loads, after that fails, and until one is ready.

    A failed load leaves nothing behind. With `stop_serving`, the store of the one served is gone before the new one's
    triples are counted.
    """
    overrides = {"FUSEKI_URL": fuseki_url, "FUSEKI_BASE": str(fuseki_base), "JENA_HOME": str(settings.jena_home)}
    app = make_app(real_stages=True, settings=overrides)
    seen: list[tuple[bool, list[str]]] = []

    def upload(client: TestClient, name: str, **fields: str) -> None:
        comment = f"<{EX}{name}> <http://www.w3.org/2000/01/rdf-schema#comment> 'about {name}' ."
        content = turtle(f"{EX}{name}", extra=comment)
        files = {"ontology": ("o.ttl", content.encode())}
        response = client.post("/_browl/admin/upload", data={"reasoner": "none", **fields}, files=files)
        assert response.status_code == 200
        client.call(app.state.jobs.wait)

    async def datasets() -> list[str]:
        async with httpx2.AsyncClient(base_url=fuseki_url) as http:
            return await browl_datasets(http)

    with TestClient(app) as client:

        def first_served() -> bool:
            response = client.get("/first")
            assert (response.status_code == 200) is ("about first" in response.text)  # read from its store
            return response.status_code == 200

        async def look(settings: Settings, store: Path) -> dict[str | None, int]:
            seen.append((await asyncio.to_thread(first_served), await datasets()))
            return await count_store(settings, store) if len(seen) > 1 else {None: 99}

        upload(client, "first")
        assert first_served()
        monkeypatch.setattr(browl.loading, "count_store", look)
        upload(client, "second")
        assert app.state.jobs.state.failed_stage == JobStage.LOADING
        assert client.call(datasets) == ["gen-1"]
        assert not store_path(settings, 2).exists()
        assert first_served()
        upload(client, "third")
        assert app.state.jobs.state.ready_generation == 3
        assert client.call(datasets) == ["gen-3"]
        assert not first_served()
        upload(client, "fourth", stop_serving="true")
        assert app.state.jobs.state.ready_generation == 4
        assert client.call(datasets) == ["gen-4"]
    assert seen == [(True, ["gen-1"]), (True, ["gen-1"]), (False, [])]


def test_app_refuses_invalid_iris(settings: Settings, fuseki_url: str, fuseki_base: Path) -> None:
    """Check that an upload with invalid IRIs, which Jena loads with a warning, fails early, naming them (#267).

    Fuseki would serve them, but browl's parsing of its results or the OWLAPI's of an entity's axioms would fail. The
    load fails in the imports stage instead, before anything reaches the store, so the dataset isn't replaced.
    """
    overrides = {"FUSEKI_URL": fuseki_url, "FUSEKI_BASE": str(fuseki_base), "JENA_HOME": str(settings.jena_home)}
    app = make_app(real_stages=True, settings=overrides)
    with TestClient(app) as client:
        ontology = turtle(f"{EX}o", extra=f"<{EX}a|b> <{EX}p> <{EX}c#d#e> .")
        files = {"ontology": ("o.ttl", ontology.encode())}
        assert client.post("/_browl/admin/upload", data={"reasoner": "none"}, files=files).status_code == 200
        client.call(app.state.jobs.wait)
        state = app.state.jobs.state
        assert state.failed_stage == JobStage.IMPORTS
        assert state.reason == (
            "invalid IRIs: the uploaded file holds 2 IRIs not valid by RFC 3987: 'http://example.org/a|b',"
            " 'http://example.org/c#d#e'. Correct the IRIs, and upload it again."
        )
        assert state.generation == 1
        assert not store_path(settings, 1).exists()
        assert "upload it again" in client.get("/_browl/admin/status").text


@pytest.mark.parametrize(
    ("name", "total", "added"),
    [
        (
            "Ontology",
            1_200_000,
            [
                ("Ontology: adding triples", 0.0),
                ("Ontology: added 1,000,000 of 1,200,000 triples (83%)", 1_000_000 / 1_200_000),
            ],
        ),
        (None, None, [("Adding triples", None), ("Added 1,000,000 triples", None)]),
    ],
)
def test_loader_progress(name: str | None, total: int | None, added: list[tuple[str, float | None]]) -> None:
    """Check the triples added, then the index phases, followed in `tdb2.tdbloader`'s recorded output (no JVM).

    The index phase's total is the count the loader gives once it has added them, even if it wasn't known before.
    """
    reports: list[tuple[str, float | None]] = []
    progress = LoaderProgress(name, total, lambda detail, fraction: reports.append((detail, fraction)))
    for line in (DATA / "output" / "tdbloader.log").read_text().splitlines():
        progress.add(line)
    prefix = "" if name is None else f"{name}: "
    indexes = [
        ("writing the primary index", None),
        ("finished index SPO", None),
        ("building the other indexes from SPO", 0.0),
        ("indexed 1,000,000 of 1,200,000 triples (83%)", 1_000_000 / 1_200_000),
        ("finished index OSP", None),
        ("finished index POS", None),
    ]
    expected = [(f"{prefix}{detail}" if name else detail[0].upper() + detail[1:], part) for detail, part in indexes]
    assert reports == added + expected


def test_loader_progress_skips_other_lines() -> None:
    """Check that lines the loader's progress doesn't know are skipped, and a total of 0 tuples gives no percentage."""
    reports: list[tuple[str, float | None]] = []
    progress = LoaderProgress(None, 10, lambda detail, fraction: reports.append((detail, fraction)))
    for line in [
        "01:43:19 WARN  riot            :: [line: 5, col: 1 ] Bad IRI: <x y>",
        "\tat org.apache.jena.riot.system.ErrorHandlerFactory.warning(ErrorHandlerFactory.java:150)",
        "01:43:19 INFO  loader          :: Add: 1,0",
        "Add: 5 big.nt (Batch: 5 / Avg: 5)",
        "01:43:19 INFO  loader          :: Finished: /data/jobs/3/big.nt: 0 tuples in 0.01s (Avg: 0)",
        "01:43:19 INFO  loader          :: Start replay index SPO",
        "01:43:19 INFO  loader          :: Add: 5 Index (Batch: 5 / Avg: 5)",
    ]:
        progress.add(line)
    assert reports == [
        ("Writing the primary index", None),
        ("Building the other indexes from SPO", None),
        ("Indexed 5 triples", None),
    ]
