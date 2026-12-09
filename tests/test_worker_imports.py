"""Tests that a render worker's modules import only what rendering needs (P-35, DESIGN.md §2.1).

Each render worker is a process of its own, so every module it imports costs memory in each one. Importing the
`browl.precache` package's whole pipeline once cost a worker 36 MB and over a second of start-up (research/P-35). The
check runs in a fresh interpreter, so what other tests imported doesn't count.
"""

import json
import subprocess
import sys

WORKER_MODULES = ("browl.axioms", "browl.usage_axioms")
"""The modules a render worker imports for its work: the Overview's axioms, and a Usage tab page's."""

ALLOWED_BROWL = frozenset(
    {
        "browl",
        "browl.admins",  # by browl.settings
        "browl.axioms",
        "browl.derived",  # by browl.precache.core
        "browl.documented",
        "browl.fuseki",  # by browl.axioms, for fetching
        "browl.jobtypes",
        "browl.names",
        "browl.nesting",
        "browl.owl",
        "browl.owlapi",
        "browl.precache",
        "browl.precache.core",  # by browl.axioms and browl.usage_axioms, for `logged_iri` and the queries
        "browl.rdf",
        "browl.settings",
        "browl.tasks",
        "browl.usage_axioms",
    }
)
"""The browl modules a worker may import."""

ALLOWED_PACKAGES = frozenset(
    {
        "annotated_types",
        "docstring_parser",
        "dotenv",  # by pydantic_settings
        "httpx2",  # by browl.fuseki
        "idna",
        "jpype",
        "langcodes",  # by browl.owl, for language tags
        "numpy",  # by JPype itself
        "pydantic",
        "pydantic_core",
        "pydantic_settings",
        "typing_extensions",
        "typing_inspection",
    }
)
"""The third-party packages a worker may import, by their top-level names."""

_IMPORTED = """
import json, sys
before = set(sys.modules)
for name in sys.argv[1:]:
    __import__(name)
print(json.dumps(sorted(set(sys.modules) - before)))
"""


def test_worker_imports_only_what_it_needs() -> None:
    """A worker's modules import no browl module or third-party package beyond the allowed ones.

    If this fails, a change made a worker import more: such as a module that imports the web app (FastAPI, Jinja2), or
    a package `__init__` that imports its modules. Import what's needed from a lighter module, or, if the worker really
    needs it, add it to the allowed sets with a comment saying what imports it.
    """
    found = subprocess.run(
        [sys.executable, "-c", _IMPORTED, *WORKER_MODULES], check=True, capture_output=True, text=True
    ).stdout
    imported = set(json.loads(found))
    browl = {name for name in imported if name == "browl" or name.startswith("browl.")}
    packages = {name.split(".")[0] for name in imported if not name.startswith("_")} - set(sys.stdlib_module_names)
    assert sorted(browl - ALLOWED_BROWL) == []
    assert sorted(packages - ALLOWED_PACKAGES - {"browl"}) == []
