"""Time ordinary pages while other clients load hostile ones (research/P-89/README.md), on the stack "hostile".

Usage: python research/P-89/mixed.py PORT LABEL [SECONDS]

One client requests random ordinary pages, one after another, for SECONDS (12) beside each of: nothing; 1, 4 and 8
clients requesting the pages with 100,000 characters of different names; and 4 such clients whose pages leave out the
links, to tell the links' part from the pages' other work. A request whose connection the app had closed as idle
(uvicorn's 5 s) is sent again, as browsers do.
"""

import http.client
import random
import sys
import threading
import time

from common import SEED, database, get, pages, summary


def main(port: int, label: str, seconds: float) -> None:
    urls = dict(pages(database("hostile")))
    hostile = [url for iri, url in urls.items() if "HOSTILE_names" in iri]
    ordinary = sorted(url for iri, url in urls.items() if "HOSTILE" not in iri and "SHARER" not in iri)

    def load(stop: threading.Event, times: list[float], links: bool, start: int) -> None:
        client = http.client.HTTPConnection("127.0.0.1", port)
        while not stop.is_set():
            begun = time.perf_counter()
            get(client, hostile[start % len(hostile)], links)
            times.append((time.perf_counter() - begun) * 1000)
            start += 1

    print(f"{label}: ordinary pages, median / p95 / max ms (pages); hostile pages, median / p95 / max ms (pages)")
    client = http.client.HTTPConnection("127.0.0.1", port)
    for clients, links in ((0, True), (1, True), (4, True), (8, True), (4, False)):
        chosen = random.Random(SEED)
        stop, slow, times = threading.Event(), [], []
        threads = [threading.Thread(target=load, args=(stop, slow, links, n), daemon=True) for n in range(clients)]
        for thread in threads:
            thread.start()
        time.sleep(1)
        end = time.perf_counter() + seconds
        while time.perf_counter() < end:
            begun = time.perf_counter()
            get(client, chosen.choice(ordinary))
            times.append((time.perf_counter() - begun) * 1000)
        stop.set()
        for thread in threads:
            thread.join()
        beside = f"{summary(slow, 0)} ({len(slow)})" if slow else "none"
        what = f"{clients} hostile clients" + ("" if links else ", no links")
        print(f"  {what}: {summary(times, 0)} ({len(times)}); {beside}")


if __name__ == "__main__":
    main(int(sys.argv[1]), sys.argv[2], float(sys.argv[3]) if len(sys.argv) > 3 else 12)
