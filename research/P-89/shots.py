"""Take screenshots of real pages' annotations panels with links in their prose (research/P-89/README.md).

Usage: python research/P-89/shots.py OUT_DIR HPO_PORT UBERON_PORT RADLEX_PORT
"""

import sys
from pathlib import Path

from common import database, pages
from playwright.sync_api import sync_playwright

QUIET = """
.annotations bdi.value a, .annotations bdi.value .mention {
  color: inherit;
  text-decoration-line: underline;
  text-decoration-color: color-mix(in srgb, currentColor 35%, transparent);
  text-decoration-thickness: 1px;
}
.annotations bdi.value a:hover, .annotations bdi.value .mention:hover {
  color: var(--accent);
  text-decoration-color: currentColor;
}
"""
SHOTS = [  # name, stack, the end of the entity's IRI, theme, whether quieter, the choice to open
    ("hpo-typical", "hpo", "/HP_0000197", "light", False, None),
    ("uberon-typical", "uberon", "/UBERON_0001347", "light", False, None),
    ("radlex-typical", "radlex", "/RID35317", "light", False, None),
    ("uberon-dense-p95", "uberon", "/UBERON_0014549", "light", False, None),
    ("uberon-dense-p95-quiet", "uberon", "/UBERON_0014549", "light", True, None),
    ("uberon-most-links", "uberon", "/UBERON_0001264", "light", False, None),
    ("uberon-most-links-quiet", "uberon", "/UBERON_0001264", "light", True, None),
    ("hpo-glutamic-acid-choice", "hpo", "/CHEBI_16015", "light", False, "glutamic acid"),
    ("hpo-typical-dark", "hpo", "/HP_0000197", "dark", False, None),
]


def main(out: Path, ports: dict[str, str]) -> None:
    out.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        for name, stack, ending, theme, quiet, choice in SHOTS:
            (url,) = [url for iri, url in pages(database(stack)) if iri.endswith(ending)]
            page = browser.new_page(viewport={"width": 1280, "height": 900}, color_scheme=theme, device_scale_factor=2)
            page.goto(f"http://localhost:{ports[stack]}{url}")
            page.wait_for_load_state("networkidle")
            if quiet:
                page.add_style_tag(content=QUIET)
            if choice:
                page.locator(".mention", has_text=choice).first.click()
                page.locator(".mention-choices:popover-open").wait_for()
            page.screenshot(path=out / f"{name}.png")
            print(out / f"{name}.png", url)
            page.close()
        browser.close()


if __name__ == "__main__":
    main(Path(sys.argv[1]), dict(zip(("hpo", "uberon", "radlex"), sys.argv[2:5], strict=True)))
