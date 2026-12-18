"""P-51: the Usage tab and the API's usages for the largest annotation properties, before and after the usage table.

Usage: poetry run python research/P-51/usage.py URL NAME LABEL [--runs N] [IRI ...]

Runs browl's app in a test client, with its render workers (`ROBOT_JAR`, default .cache/robot.jar) and a load job whose
only stage pre-caches every hook from Fuseki's `gen-1` (generation 1, no imports) into data/NAME-LABEL-app/; the job's
end starts the usage table's build. While it builds, and again once it's ready, each IRI (by default `rdfs:label`
and `oboInOwl:hasDbXref`) gets `--runs` timed requests after a warm-up: the Usage tab's label (`usage-count`), the
tab's first, middle and last pages (`panel=1`), the API's usages (`api/v1/entity/usage`, 25 subjects a page) at the
same three places, and its page. An IRI that isn't an entity (as `rdfs:label` before P-51) is recorded as 404. Then
times the autocomplete for a few queries (N-2) and a few class pages (N-3). Server and client run in one process, so
the client's time is included. Writes data/NAME-LABEL-usage.json. Serve the store with the `browl-fuseki` image, as
README.md's Setup says. LABEL names the code: run it with `PYTHONPATH` set to another checkout's root (as `before`).
"""

import argparse
import json
import math
import os
import shutil
import statistics
import time
from pathlib import Path

import httpx2
from fastapi.testclient import TestClient

import browl
from browl.app import create_app
from browl.enums import JobStage
from browl.jobs import JobContext
from browl.precache.stage import pre_cache
from browl.settings import Settings

HERE = Path(__file__).parent
DATA = HERE / "data"
ROBOT_JAR = HERE.parents[1] / ".cache" / "robot.jar"
IRIS = ("http://www.w3.org/2000/01/rdf-schema#label", "http://www.geneontology.org/formats/oboInOwl#hasDbXref")
PAGE_USAGES = 50  # browl.usage_tab.PAGE_USAGES
API_PAGE = 25  # browl.api.USAGE_PAGE
SUGGEST = ("homo", "escherichia coli", "label", "rdfs:label", "sapiens", "bacteria")
CLASSES = ("http://purl.obolibrary.org/obo/NCBITaxon_9606", "http://purl.obolibrary.org/obo/NCBITaxon_2")


def summary(values: list[float]) -> dict:
    ordered = sorted(values)
    p95 = ordered[min(len(ordered) - 1, round(0.95 * (len(ordered) - 1)))]
    return {"p50": round(statistics.median(ordered), 1), "p95": round(p95, 1), "max": round(ordered[-1], 1)}


def timed(client: TestClient, path: str, params: dict[str, str]) -> tuple[float, httpx2.Response]:
    start = time.perf_counter()
    response = client.get(path, params=params)
    return (time.perf_counter() - start) * 1000, response


def measure(client: TestClient, path: str, params: dict[str, str], runs: int) -> dict:
    """Time a request `runs` times after a warm-up."""
    timed(client, path, params)
    results = [timed(client, path, params) for _ in range(runs)]
    statuses = sorted({response.status_code for _, response in results})
    last = results[-1][1]
    return {
        "status": statuses,
        "ms": summary([ms for ms, _ in results]),
        "runs_ms": [round(ms, 1) for ms, _ in results],
        "bytes": len(last.content),
        "preparing": "prepar" in last.text.lower(),
        "text": last.text[:160] if path.endswith("usage-count") or last.status_code != 200 else None,
    }


def usage_count(client: TestClient, iri: str) -> int | None:
    """Return the entity's usages as the API counts them, or None while the table builds."""
    response = client.get("/_browl/api/v1/entity/usage", params={"iri": iri, "page_size": 1})
    if response.status_code != 200:
        return None
    return response.json()["usages"]


def located(client: TestClient, iri: str) -> tuple[str, dict[str, str]] | None:
    """Return the path and query that serve the entity's page, as a browser asks for it; None if it isn't an entity.

    A hash URL's page is what the hash-IRI script fetches (`hash?path=…&fragment=…`), as the server never sees the
    fragment; a fallback URL's is `iri?iri=…` itself.
    """
    response = client.get("/_browl/iri", params={"iri": iri}, follow_redirects=False)
    if response.status_code == 404:
        return None
    if response.status_code == 200:
        return "/_browl/iri", {"iri": iri}
    url = httpx2.URL(response.headers["location"])
    if url.fragment:
        return "/_browl/hash", {"path": url.path, "fragment": url.fragment}
    return url.path, {}


def entity_runs(client: TestClient, iri: str, runs: int, listed: int | None, subjects: int | None) -> dict:
    """Time the tab's label, its pages and the API's pages for one entity; the last pages only if the size is known."""
    found = located(client, iri)
    if found is None:
        return {"status": 404}
    path, query = found
    row: dict = {"url": [path, query], "page": measure(client, path, query, runs)}
    row["usage_count"] = measure(client, "/_browl/usage-count", {"iri": iri}, runs)
    last = max(1, math.ceil(listed / PAGE_USAGES)) if listed else 1
    for page in sorted({1, (last + 1) // 2, last}):
        params = query | {"tab": "usage", "panel": "1", "page": str(page)}
        row[f"tab_page_{page}"] = measure(client, path, params, runs)
    last = max(1, math.ceil(subjects / API_PAGE)) if subjects else 1
    for page in sorted({1, (last + 1) // 2, last}):
        params = {"iri": iri, "page": str(page), "page_size": str(API_PAGE)}
        row[f"api_page_{page}"] = measure(client, "/_browl/api/v1/entity/usage", params, runs)
    return row


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("url")
    parser.add_argument("name")
    parser.add_argument("label")
    parser.add_argument("iris", nargs="*", default=IRIS)
    parser.add_argument("--runs", type=int, default=10)
    args = parser.parse_args()
    data_dir = DATA / f"{args.name}-{args.label}-app"
    shutil.rmtree(data_dir, ignore_errors=True)
    settings = Settings.model_validate(
        {
            "BASE_URL": "http://purl.obolibrary.org/obo/",
            "AUTH_DISABLED": True,
            "DATA_DIR": str(data_dir),
            "FUSEKI_URL": args.url,
            "ROBOT_JAR": os.environ.get("ROBOT_JAR", str(ROBOT_JAR)),
        }
    )

    async def stage(context: JobContext) -> None:
        async with httpx2.AsyncClient(base_url=args.url, timeout=3600) as http:
            await pre_cache(context, http)

    app = create_app(settings, stages={JobStage.PRE_CACHING: stage}, usage_tables=True)
    result: dict = {"code": str(Path(browl.__file__).parent)}
    with TestClient(app, base_url="http://localhost") as client:  # a host the app allows (`allowed_hosts`)
        start = time.perf_counter()
        client.portal.call(app.state.jobs.start)
        client.portal.call(app.state.jobs.wait)
        result["pre_cached_s"] = round(time.perf_counter() - start, 1)
        print(f"pre-cached in {result['pre_cached_s']} s", flush=True)
        table_start = time.perf_counter()
        result["building"] = {iri: entity_runs(client, iri, min(args.runs, 5), None, None) for iri in args.iris}
        print(json.dumps(result["building"])[:2000], flush=True)
        while usage_count(client, args.iris[-1]) is None:
            time.sleep(2)
        result["table_ready_after_s"] = round(time.perf_counter() - table_start, 1)
        print(f"usage table ready after {result['table_ready_after_s']} s", flush=True)
        ready = {}
        for iri in args.iris:
            response = client.get("/_browl/api/v1/entity/usage", params={"iri": iri, "page_size": 1})
            if response.status_code != 200:
                ready[iri] = {"status": response.status_code}
                continue
            body = response.json()
            listed, subjects = body["usages"], body["total"]
            ready[iri] = {"usages": listed, "subjects": subjects} | entity_runs(
                client, iri, args.runs, listed, subjects
            )
            print(json.dumps({iri: {k: v.get("ms", v) if isinstance(v, dict) else v for k, v in ready[iri].items()}}))
        result["ready"] = ready
        result["suggest"] = {
            text: measure(client, "/_browl/search", {"q": text, "suggest": "1"}, args.runs) for text in SUGGEST
        }
        result["class_pages"] = {
            iri: measure(client, *found, args.runs) for iri in CLASSES if (found := located(client, iri)) is not None
        }
    (DATA / f"{args.name}-{args.label}-usage.json").write_text(json.dumps(result, indent=1))


if __name__ == "__main__":
    main()
