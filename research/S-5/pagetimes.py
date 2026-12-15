"""Time entity pages in headless Chromium, as docs/COMPARISONS.md's Speed section defines the metrics (S-5b).

Each metric is the time from the start of the page's navigation (`performance.now()`, whose origin is the navigation's
start) until a marker element is visible, checked once a frame by a script injected before the page's own. The
markers, for each tool:

- browl (rendered on the server, `browl/templates/`):
  - `overview`: the Overview tab's panel, `#tab-panel .overview`.
  - `tree`: the hierarchy column's first tree item, `#hierarchy-column .tree [role=treeitem]`.
  - `count`: the Usage tab's label, once htmx has swapped in its count (`#tab-usage` without its `span[hx-get]`).
  - `swap`: the Usage tab's panel, `#tab-panel section.usage`, after a click on `#tab-usage` (made once the three
    above are shown), timed from the click.
  - `usage`: the same panel on the Usage tab's own URL (`?tab=usage`), loaded on its own.
- OLS4 (rendered in the browser from API calls, `frontend/src/pages/ontologies/entities/`):
  - `overview`: the entity's own section, `span.link-entity` (rendered only once the ontology and entity have
    loaded), with the "Loading entity..." overlay gone.
  - `usage`: "Related from", once every page of `relatedFrom` has arrived (the frontend fetches them all, then
    renders) and its heading is visible; or, for a class with none, which renders nothing, the frame after the last
    page arrived.
  - `tree`: the current entity's node in the class tree, `.ols-tree-item[aria-current=true]`, with the tree's
    loading status, spinners and descendant-count placeholders gone.

Requests to hosts other than localhost are aborted for both tools (OLS4's page loads Google Fonts, EBI's icon font and
its docbot chat widget from the internet), so only the local stack is timed. One browser context per run, so static
files are cached after the first page, as for a visitor browsing; each run starts with an untimed view of the tool's
home page. A page whose marks aren't all shown within 10 s (`TIMEOUT_MS`) is recorded with them missing, and its tab is
closed, so a page that keeps the browser busy doesn't hold up the next.

Usage (from the repo root, the stack running):
    poetry run python research/S-5/pagetimes.py browl <onto> <iris-file> <n> <label> <out.jsonl> [--kind overview|usage]
    poetry run python research/S-5/pagetimes.py ols4 <onto> <iris-file> <n> <label> <out.jsonl>
The sample is the file's first 5 lines (the hubs) and n - 5 of the rest, chosen with a fixed seed (`sample`).
"""

import argparse
import asyncio
import json
import random
import time
from pathlib import Path
from urllib.parse import quote, urlsplit

from playwright.async_api import BrowserContext, Page, Route, async_playwright

BROWL = "http://localhost:8001"
OLS4 = "http://localhost:8081"
TIMEOUT_MS = 10_000
SEED = 56

# Shared by both tools: `mark(name)` records the first frame a check passes, and `note` a fact about the page, each
# reported to Python as it happens (`Tab.report`); `visible(el)` as Playwright's.
COMMON_JS = """
window.__s5 = {marks: {}, info: {}};
const report = (kind, key, value) => { try { window.__s5report(kind, key, value); } catch (e) {} };
const note = (key, value) => {
  if (window.__s5.info[key] !== value) { window.__s5.info[key] = value; report("info", key, value); }
};
const visible = (el) => !!el && el.getClientRects().length > 0 && getComputedStyle(el).visibility !== "hidden";
const mark = (name) => {
  if (name in window.__s5.marks) return;
  const t = performance.now();
  window.__s5.marks[name] = t;
  report("mark", name, t);
};
const frame = () => { try { check(); } finally { requestAnimationFrame(frame); } };
requestAnimationFrame(frame);
"""

BROWL_JS = """
const check = () => {
  if (visible(document.querySelector("#tab-panel .overview"))) mark("overview");
  if (visible(document.querySelector("#hierarchy-column .tree [role=treeitem]"))) mark("tree");
  const tab = document.querySelector("#tab-usage");
  if (tab && document.readyState !== "loading" && !tab.querySelector("span[hx-get]")) {
    mark("count");
    note("count_label", tab.textContent.trim());
  }
  const usage = document.querySelector("#tab-panel section.usage");
  if (visible(usage) && !document.querySelector("#usage-preparing")) {
    mark("usage");
    if (!("usage_lines" in window.__s5.info)) {
      note("usage_lines", usage.querySelectorAll(".usage-line").length);
    }
  }
};
"""

# OLS4's frontend calls the API with fetch (frontend/src/app/api.ts); "Related from" renders only once every page has
# arrived (ontologiesSlice.ts), and renders nothing for a class with none, so the pages are counted as they arrive.
OLS4_JS = """
const rf = {total: null, pages: null, arrived: 0, done: null};
const fetch0 = window.fetch;
window.fetch = async (...args) => {
  const response = await fetch0(...args);
  const url = String(args[0] && args[0].url ? args[0].url : args[0]);
  if (url.includes("/relatedFrom")) {
    response.clone().json().then((body) => {
      if (!/[?&]page=/.test(url)) {
        rf.pages = body.totalPages || 1;
        rf.total = body.totalElements;
        note("related_from", body.totalElements);
        note("related_from_pages", rf.pages);
      }
      rf.arrived += 1;
      if (rf.pages !== null && rf.arrived >= rf.pages) rf.done = performance.now();
    }).catch(() => {});
  }
  return response;
};
const check = () => {
  const overlay = [...document.querySelectorAll("div.fixed")].some((el) => el.textContent.includes("Loading entity"));
  if (visible(document.querySelector("span.link-entity")) && !overlay) mark("overview");
  if (rf.done !== null) {
    if (rf.total === 0) mark("usage");
    else if ([...document.querySelectorAll("div.font-bold")].some((el) => el.textContent.trim() === "Related from"
      && visible(el))) mark("usage");
  }
  const current = document.querySelector(".ols-tree-item[aria-current=true]");
  if (visible(current)
      && ![...document.querySelectorAll("p[role=status]")].some((el) => el.textContent.includes("Loading tree"))
      && ![...document.querySelectorAll(".spinner-default.w-7")].some(visible)
      && !document.querySelector('[aria-label="Descendant count loading"]')) mark("tree");
};
"""


def sample(iris_file: Path, n: int) -> list[str]:
    """Return the file's 5 hubs, then n - 5 of its other IRIs, chosen with a fixed seed, in that order."""
    iris = iris_file.read_text().split()
    return iris[:5] + random.Random(SEED).sample(iris[5:], n - 5)


def browl_url(iri: str) -> str:
    """Return a proxied IRI's page on browl (browl/urls.py, rule 2), `/{host}{path}`; sampled IRIs need no escaping."""
    parts = urlsplit(iri)
    return f"{BROWL}/{parts.netloc}{parts.path}"


def ols4_url(onto: str, iri: str) -> str:
    """Return a class's page on OLS4's frontend, with its IRI double-encoded as the frontend's own links have it."""
    return f"{OLS4}/ontologies/{onto}/classes/{quote(quote(iri, safe=''), safe='')}?lang=en"


async def local_only(route: Route) -> None:
    host = urlsplit(route.request.url).hostname
    await (route.continue_() if host in ("localhost", "127.0.0.1") else route.abort())


class Tab:
    """The browser tab the pages load in, and the marks and info its pages report through `__s5report`.

    Reports arrive as the page makes them, so a page whose main thread then stays busy (OLS4's tree, for some classes)
    has its earlier marks recorded; such a tab is closed rather than waited on, and the next page gets a new one.
    """

    def __init__(self, context: BrowserContext) -> None:
        self.context = context
        self.page: Page | None = None
        self.marks: dict[str, float] = {}
        self.info: dict[str, object] = {}

    def report(self, source: object, kind: str, key: str, value: object) -> None:
        if kind == "mark":
            self.marks.setdefault(key, value)  # type: ignore[arg-type]
        else:
            self.info[key] = value

    async def ready(self) -> Page:
        if self.page is None:
            self.page = await self.context.new_page()
        return self.page

    async def abandon(self) -> None:
        page, self.page = self.page, None
        if page is not None:
            await page.close()

    async def wait(self, wanted: list[str]) -> list[str]:
        """Wait for the marks, up to `TIMEOUT_MS`; return those still missing."""
        deadline = time.perf_counter() + TIMEOUT_MS / 1000
        while (missing := [m for m in wanted if m not in self.marks]) and time.perf_counter() < deadline:
            await asyncio.sleep(0.005)
        return missing


async def view(tab: Tab, url: str, wanted: list[str]) -> dict:
    """Navigate to `url` and wait for the `wanted` marks; return the marks (ms), info, and those that timed out."""
    page = await tab.ready()
    tab.marks, tab.info = {}, {}
    t = time.perf_counter()
    await page.goto(url, wait_until="commit")
    missing = await tab.wait(wanted)
    if missing:
        await tab.abandon()
    return {
        "marks": dict(tab.marks),
        "info": dict(tab.info),
        "missing": missing,
        "wall_ms": (time.perf_counter() - t) * 1000,
    }


async def browl_overview(tab: Tab, iri: str) -> dict:
    result = await view(tab, browl_url(iri), ["overview", "tree", "count"])
    if result["missing"]:
        return result
    page = await tab.ready()
    clicked = await page.evaluate(
        "() => { const t = performance.now(); document.querySelector('#tab-usage').click(); return t; }"
    )
    if await tab.wait(["usage"]):
        result["missing"] = ["swap"]
        await tab.abandon()
    else:
        result["marks"]["swap"] = tab.marks["usage"] - clicked
        result["info"] |= tab.info
    return result


async def run(args: argparse.Namespace) -> None:
    iris = sample(Path(args.iris_file), args.n)
    out = Path(args.out)
    async with async_playwright() as p:
        browser = await p.chromium.launch()
        context = await browser.new_context(viewport={"width": 1366, "height": 900})
        tab = Tab(context)
        await context.expose_binding("__s5report", tab.report)
        await context.add_init_script(COMMON_JS + (BROWL_JS if args.tool == "browl" else OLS4_JS))
        await context.route("**/*", local_only)
        page = await tab.ready()
        await page.goto((BROWL if args.tool == "browl" else OLS4) + "/", wait_until="load")
        await page.wait_for_timeout(2000)
        started = time.time()
        with out.open("a") as f:  # noqa: ASYNC230 — one line a page, between page loads
            for i, iri in enumerate(iris):
                if args.tool == "browl" and args.kind == "overview":
                    result = await browl_overview(tab, iri)
                elif args.tool == "browl":
                    result = await view(tab, browl_url(iri) + "?tab=usage", ["usage"])
                else:
                    result = await view(tab, ols4_url(args.onto, iri), ["overview", "usage", "tree"])
                row = {"tool": args.tool, "onto": args.onto, "label": args.label, "kind": args.kind, "i": i, "iri": iri}
                f.write(json.dumps(row | result) + "\n")
                f.flush()
        await browser.close()
    print(
        json.dumps(
            {
                "tool": args.tool,
                "onto": args.onto,
                "label": args.label,
                "kind": args.kind,
                "pages": len(iris),
                "s": round(time.time() - started),
            }
        )
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("tool", choices=["browl", "ols4"])
    parser.add_argument("onto")
    parser.add_argument("iris_file")
    parser.add_argument("n", type=int)
    parser.add_argument("label")
    parser.add_argument("out")
    parser.add_argument("--kind", choices=["overview", "usage"], default="overview")
    asyncio.run(run(parser.parse_args()))
