"""Reproduce OLS4's slow class trees without pagetimes.py's injected script (S-5b).

For each class, opens its OLS4 page in headless Chromium and reports when the class's own tree node
(`.ols-tree-item[aria-current=true]`) appears, whether the page's main thread then answers within 20 s, and how many
tree items it rendered. External hosts are blocked, as in pagetimes.py.

Usage (OLS4 serving the ontology): poetry run python research/S-5/ols4-tree-repro.py <onto> <iri> [iri ...]
"""

import asyncio
import sys
import time
from urllib.parse import quote, urlsplit

from playwright.async_api import Route, async_playwright


async def local_only(route: Route) -> None:
    host = urlsplit(route.request.url).hostname
    await (route.continue_() if host in ("localhost", "127.0.0.1") else route.abort())


async def main(onto: str, iris: list[str]) -> None:
    async with async_playwright() as p:
        browser = await p.chromium.launch()
        context = await browser.new_context(viewport={"width": 1366, "height": 900})
        await context.route("**/*", local_only)
        for iri in iris:
            page = await context.new_page()
            url = f"http://localhost:8081/ontologies/{onto}/classes/{quote(quote(iri, safe=''), safe='')}?lang=en"
            t = time.perf_counter()
            await page.goto(url, wait_until="commit")
            try:
                await page.wait_for_selector(".ols-tree-item[aria-current=true]", timeout=60_000)
                print(iri, "tree node after", round(time.perf_counter() - t, 1), "s")
            except Exception:  # noqa: BLE001
                print(iri, "no tree node in 60 s")
            try:
                t2 = time.perf_counter()
                await asyncio.wait_for(page.evaluate("1"), 20)
                items = await page.locator(".ols-tree-item").count()
                print(f"  main thread answered in {time.perf_counter() - t2:.2f} s; tree items: {items}")
            except TimeoutError:
                print("  main thread busy for over 20 s")
            await page.close()
        await browser.close()


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1], sys.argv[2:]))
