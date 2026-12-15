"""Scan browl's Uberon pages with axe-core's default rules, as S-5b's grading did: the heart page, the results for
`heart` and the class tree, each in the light and the dark theme. Used to recheck P2 after P-55 (#279).

Usage: poetry run python research/S-5/axe_browl.py <axe.min.js>, with browl-s5-uberon serving on port 8001 and axe-core
4.10.2 from npm (https://registry.npmjs.org/axe-core/-/axe-core-4.10.2.tgz). Prints the results as JSON.
"""

import json
import sys

from playwright.sync_api import sync_playwright

AXE = sys.argv[1]
BASE = "http://localhost:8001"
PAGES = {
    "browl entity": "/purl.obolibrary.org/obo/UBERON_0000948",
    "browl search": "/_browl/search?q=heart",
    "browl tree": "/_browl/tree/classes",
}
out = {}
with sync_playwright() as p:
    browser = p.chromium.launch()
    for scheme in ("light", "dark"):
        ctx = browser.new_context(bypass_csp=True, color_scheme=scheme, viewport={"width": 1280, "height": 900})
        ctx.route("**/*", lambda r: r.continue_() if r.request.url.startswith(BASE) else r.abort())
        page = ctx.new_page()
        for name, path in PAGES.items():
            page.goto(BASE + path, wait_until="networkidle")
            page.add_script_tag(path=AXE)
            res = page.evaluate("axe.run(document)")
            out[f"{name} ({scheme})"] = {
                "version": res["testEngine"]["version"],
                "url": res["url"],
                "violations": [
                    {"id": v["id"], "impact": v["impact"], "nodes": len(v["nodes"]), "help": v["help"]}
                    for v in res["violations"]
                ],
                "passes": len(res["passes"]),
            }
        ctx.close()
    browser.close()
print(json.dumps(out, indent=1))
