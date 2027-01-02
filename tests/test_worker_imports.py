"""Tests that a worker's modules import only what its work needs, and the web process starts no JVM (P-35, P-94).

Each worker is a process of its own, so every module it imports costs memory in each one. Importing the
`browl.precache` package's whole pipeline once cost a render worker about 36 MB and 0.65 s of start-up, measured in
the app's image (research/P-35). The check runs in a fresh interpreter, so what other tests imported doesn't count.
"""

import json
import subprocess
import sys
import sysconfig
from collections.abc import Sequence
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent

RENDER_MODULES = ("browl.render_worker", "browl.axioms", "browl.usage_axioms")
"""The modules a render worker imports: its entry module, and those for the Overview's axioms and a Usage tab page's."""

RENDER_BROWL = frozenset(
    {
        "browl",
        "browl.annotation_properties",  # by browl.axioms (`fragment_predicates`; standard library and browl.rdf only)
        "browl.axioms",
        "browl.caches",  # by browl.documented (standard library only)
        "browl.derived",  # by browl.precache.core
        "browl.documented",  # by browl.owl
        "browl.durable",  # by browl.derived (standard library only)
        "browl.emails",  # by browl.settings (standard library only)
        "browl.enums",  # by browl.owl, browl.axioms and browl.derived (standard library only)
        # By browl.axioms' fetching code (`fetch_fragment`) and browl.precache.core: a known gap, as a worker doesn't
        # fetch, which P-35's implementation may split out.
        "browl.fuseki",
        "browl.iris",  # by browl.rdf (standard library only)
        "browl.jobtypes",  # by browl.precache.core
        "browl.language_tags",  # by browl.rdf and browl.settings
        "browl.logs",  # by browl.worker (standard library only)
        "browl.names",  # by browl.owl
        "browl.nesting",
        "browl.owl",
        "browl.owlapi",
        "browl.precache",  # the package of browl.precache.core, which imports none of its modules
        "browl.precache.core",  # by browl.axioms (`logged_iri` and the queries) and browl.usage_axioms (`logged_iri`)
        "browl.prctl",  # by browl.worker, to die with the web process (`die_with_parent`)
        "browl.rdf",
        "browl.render_worker",
        "browl.routes",  # by browl.settings, for RESERVED_PREFIX's default (standard library only)
        "browl.settings",  # by browl.names
        "browl.tasks",
        "browl.usage_axioms",
        "browl.worker",  # by browl.render_worker
    }
)
"""The browl modules a render worker imports."""

RENDER_PACKAGES = frozenset(
    {
        "_jpype",  # by jpype: its extension module
        "annotated_types",  # by pydantic
        "docstring_parser",  # by browl.documented
        "dotenv",  # by pydantic_settings
        "httpx2",  # by browl.fuseki (about 2 MB with idna): the same gap as browl.fuseki's
        "iana_bcp47",  # by browl.language_tags; its registry is read only when a language is looked up
        "idna",  # by httpx2
        "jpype",
        "numpy",  # by jpype
        "pydantic",
        "pydantic_core",  # by pydantic
        "pydantic_settings",  # by browl.settings
        "typing_extensions",  # by pydantic
        "typing_inspection",  # by pydantic
    }
)
"""The third-party packages a render worker imports, by their top-level names."""

SEARCH_BROWL = frozenset(
    {
        "browl",
        "browl.caches",  # by browl.search (standard library only)
        "browl.derived",
        "browl.durable",  # by browl.derived (standard library only)
        "browl.emails",  # by browl.settings (standard library only)
        "browl.enums",
        "browl.iris",  # by browl.rdf (standard library only)
        "browl.language_tags",  # by browl.rdf and browl.settings
        "browl.logs",  # by browl.worker (standard library only)
        "browl.names",
        "browl.prctl",  # by browl.worker, to die with the web process (`die_with_parent`)
        "browl.rdf",
        "browl.routes",  # by browl.settings (standard library only)
        "browl.search",
        "browl.search_worker",
        "browl.settings",  # by browl.names
        "browl.worker",
    }
)
"""The browl modules a search worker imports."""

SEARCH_PACKAGES = frozenset(
    {
        "annotated_types",  # by pydantic
        "dotenv",  # by pydantic_settings
        "iana_bcp47",  # by browl.language_tags
        "pydantic",
        "pydantic_core",  # by pydantic
        "pydantic_settings",  # by browl.settings
        "typing_extensions",  # by pydantic
        "typing_inspection",  # by pydantic
    }
)
"""The third-party packages a search worker imports, by their top-level names."""

_IMPORTED = """
import json, sys
before = set(sys.modules)
for name in sys.argv[1:]:
    __import__(name)
import browl
imported = sorted(set(sys.modules) - before)
files = {name: getattr(sys.modules.get(name), "__file__", None) for name in {each.split(".")[0] for each in imported}}
print(json.dumps({"before": sorted(before), "imported": imported, "files": files, "browl": browl.__file__}))
"""


_NO_JVM = """
import sys
import jpype
from fastapi.testclient import TestClient
from browl.app import create_app
from browl.render import Renderer
from browl.settings import Settings

class Unused(Renderer):
    async def call(self, request):
        raise AssertionError("rendered")

settings = Settings.model_validate({"BASE_URL": "http://example.org/", "AUTH_DISABLED": True, "DATA_DIR": sys.argv[1]})
app = create_app(settings, renderer=Unused(), stages={}, usage_tables=False, search_workers=False)
with TestClient(app, base_url="http://example.org") as client:
    client.get("/_browl/health")
print(jpype.isJVMStarted())
"""


def _is_stdlib(name: str, file: str | None) -> bool:
    """Return whether a top-level module, loaded from `file`, is the standard library's, private ones included.

    `sys.stdlib_module_names` leaves out some private modules, such as `_sysconfigdata_*`, so one loaded from the
    standard library's directories, and not from their `site-packages`, counts too.
    """
    if name in sys.stdlib_module_names:
        return True
    if file is None:
        return False
    path = Path(file).resolve()
    stdlib = {Path(sysconfig.get_paths()[key]).resolve() for key in ("stdlib", "platstdlib")}
    return "site-packages" not in path.parts and any(path.is_relative_to(each) for each in stdlib)


@pytest.mark.parametrize(
    ("modules", "allowed_browl", "allowed_packages"),
    [
        pytest.param(RENDER_MODULES, RENDER_BROWL, RENDER_PACKAGES, id="render"),
        pytest.param(("browl.search_worker",), SEARCH_BROWL, SEARCH_PACKAGES, id="search"),
    ],
)
def test_worker_imports_only_what_it_needs(
    modules: Sequence[str], allowed_browl: frozenset[str], allowed_packages: frozenset[str]
) -> None:
    """A worker's modules import exactly the allowed browl modules and third-party packages.

    If this fails with modules not allowed, a change made a worker import more: such as a module that imports the web
    app (FastAPI, Jinja2), or a package `__init__` that imports its modules. Import what's needed from a lighter module,
    or, if the worker really needs it, add it to the allowed sets with a comment saying what imports it. If it fails
    with allowed modules not imported, a change made a worker import less: remove them from the allowed sets.
    """
    found = json.loads(
        subprocess.run(
            [sys.executable, "-c", _IMPORTED, *modules], check=True, capture_output=True, text=True, cwd=ROOT
        ).stdout
    )
    assert Path(found["browl"]).resolve().is_relative_to(ROOT.resolve()), "the probe imported another checkout's browl"
    assert not [name for name in found["before"] if name.split(".")[0] == "browl"], "browl was imported at start-up"
    imported = set(found["imported"])
    browl = {name for name in imported if name.split(".")[0] == "browl"}
    packages = {name for name, file in found["files"].items() if name != "browl" and not _is_stdlib(name, file)}
    assert sorted(browl - allowed_browl) == [], "not allowed: import less, or allow them with a comment"
    assert sorted(allowed_browl - browl) == [], "allowed but not imported: remove them"
    assert sorted(packages - allowed_packages) == [], "not allowed: import less, or allow them with a comment"
    assert sorted(allowed_packages - packages) == [], "allowed but not imported: remove them"


def test_web_process_starts_no_jvm(tmp_path: Path) -> None:
    """The web process, started and serving, starts no JVM: only render workers do (DESIGN.md §2.1).

    In a fresh interpreter, as another test may have started the test process's JVM.
    """
    found = subprocess.run(
        [sys.executable, "-c", _NO_JVM, str(tmp_path)], check=True, capture_output=True, text=True, cwd=ROOT
    )
    assert found.stdout.strip().splitlines()[-1] == "False"
