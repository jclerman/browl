"""Time whole entity pages with the links in their prose and without (research/P-89/README.md), from one client.

Usage:
    python research/P-89/sweep.py run NAME PORT [ROUNDS]   # 500 random entities, and the 100 with the most prose
    python research/P-89/sweep.py show NAME
    python research/P-89/sweep.py sizes NAME PORT          # every page's size, from 6 clients: not for its times

A round requests every page once with links and once without, in two halves, so no page is requested twice in a row:
first every other page with links and the rest without, then the reverse, each half in its own random order.
"""

import http.client
import json
import random
import sys
import time
from concurrent.futures import ThreadPoolExecutor

from common import DATA, SEED, database, get, most_prose, pages, percentile, summary


def run(name: str, port: int, rounds: int) -> None:
    connection = database(name)
    urls = dict(pages(connection))
    chosen = random.Random(SEED)
    sample = chosen.sample(sorted(urls), 500)
    warm_up = chosen.sample(sorted(urls.keys() - set(sample)), 100)
    top = [iri for iri in most_prose(connection, 100) if iri in urls]
    everything = [(iri, "random") for iri in sample] + [(iri, "most prose") for iri in top if iri not in sample]
    client = http.client.HTTPConnection("127.0.0.1", port)
    for iri in warm_up:
        get(client, urls[iri])
    with (DATA / f"sweep-{name}.jsonl").open("w") as out:
        for half in range(2 * rounds):
            order = [(iri, group, (place + half) % 2 == 0) for place, (iri, group) in enumerate(everything)]
            chosen.shuffle(order)
            for iri, group, links in order:
                start = time.perf_counter()
                body, response = get(client, urls[iri], links)
                ms = (time.perf_counter() - start) * 1000
                times = {
                    part: float(response.headers.get(f"x-p89-{part}", 0)) for part in ("prose", "lookup", "render")
                }
                row = {"iri": iri, "group": group, "half": half, "links": links, "ms": ms, "bytes": len(body)}
                print(json.dumps(row | {"status": response.status} | times), file=out)


def show(name: str) -> None:
    rows = [json.loads(line) for line in (DATA / f"sweep-{name}.jsonl").open()]
    print(f"{name}: {len(rows):,} requests; not 200: {sum(row['status'] != 200 for row in rows)}; median / p95 / max")
    for group in ("random", "most prose"):
        some = [row for row in rows if row["group"] == group]
        on, off = ([row for row in some if row["links"] is links] for links in (True, False))
        print(f"  {group}, {len({row['iri'] for row in some})} pages")
        for part in ("ms", "render", "bytes"):
            print(f"    {part}: with {summary([r[part] for r in on])}; without {summary([r[part] for r in off])}")
        reads, lookups = ([r[part] for r in on] for part in ("prose", "lookup"))
        print(f"    read_prose: {summary(reads, 2)}; link_prose {summary(lookups, 2)}")
        for part in ("ms", "render", "bytes"):
            pairs = {(r["iri"], r["half"] // 2, r["links"]): r[part] for r in some}
            more = [ms - pairs[iri, half, False] for (iri, half, links), ms in pairs.items() if links]
            print(f"    {part}, difference of each pair: {summary(more)}; mean {sum(more) / len(more):.2f}")
        firsts = [[r["ms"] for r in rows_ if r["half"] == 0] for rows_ in (on, off)]
        print(f"    ms, first request of each page: with {summary(firsts[0])}; without {summary(firsts[1])}")
        p95s = [
            [
                round(percentile([r["ms"] for r in rows_ if r["half"] == half], 95), 1)
                for half in range(rows[-1]["half"] + 1)
            ]
            for rows_ in (on, off)
        ]
        print(f"    p95 by half: with {p95s[0]}; without {p95s[1]}")


def sizes(name: str, port: int) -> None:
    urls = pages(database(name))

    def some(part: list[tuple[str, str]]) -> list[tuple[int, str, int]]:
        client = http.client.HTTPConnection("127.0.0.1", port)
        found = []
        for iri, url in part:
            body, response = get(client, url)
            found.append((len(body), iri, response.status))
        return found

    with ThreadPoolExecutor(6) as pool:
        found = sorted((page for part in pool.map(some, [urls[n::6] for n in range(6)]) for page in part), reverse=True)
    print(f"{name}: {len(found):,} pages; not 200: {sum(status != 200 for _, _, status in found)}")
    print(f"  bytes with links: {summary([size for size, _, _ in found], 0)}")
    client = http.client.HTTPConnection("127.0.0.1", port)
    by_iri = dict(urls)
    for size, iri, _ in found[:5]:
        print(f"  {size:,} with links, {len(get(client, by_iri[iri], links=False)[0]):,} without: {iri}")


if __name__ == "__main__":
    match sys.argv[1:]:
        case ["run", name, port, *rounds]:
            run(name, int(port), int(rounds[0]) if rounds else 2)
        case ["show", name]:
            show(name)
        case ["sizes", name, port]:
            sizes(name, int(port))
        case _:
            sys.exit(__doc__)
