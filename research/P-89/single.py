"""Time each hostile page of the stack "hostile" alone, and take its size, with links and without.

Usage: python research/P-89/single.py PORT
"""

import http.client
import sys
import time

from common import database, get, pages

print("page | links | ms, fastest of 3 | link_prose, ms | template, ms | bytes")
client = http.client.HTTPConnection("127.0.0.1", int(sys.argv[1]))
for iri, url in pages(database("hostile")):
    name = iri.rpartition("/")[2]
    if "HOSTILE" not in name or ("names" in name and not name.endswith("_0")):
        continue
    for links in (True, False):
        runs = []
        for _ in range(3):
            start = time.perf_counter()
            body, response = get(client, url, links)
            runs.append(((time.perf_counter() - start) * 1000, response, len(body)))
        ms, response, size = min(runs, key=lambda run: run[0])
        parts = [float(response.headers.get(f"x-p89-{part}", 0)) for part in ("lookup", "render")]
        print(f"{name} | {links} | {ms:.0f} | {parts[0]:.0f} | {parts[1]:.0f} | {size:,} ({response.status})")
