"""Request a list of pages (urls.py) at a steady rate until killed, printing a JSON line for each (run.sh).

An open loop: requests are sent on schedule, RATE a second, whether or not earlier ones are answered, each on a
connection of its own; so slow answers pile up as visitors' would. Only the HTML is fetched. A line has when the
request was sent, its kind and URL, its status (or the exception), the response's bytes and the milliseconds to its
last byte, and how many requests were in progress when it was sent.

Usage: python traffic.py <base URL> <list>
"""

import http.client
import json
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

RATE = 4.0
TIMEOUT_S = 120
HOST = "localhost:8086"  # BASE_URL's, the only one the app accepts (stack.sh)
address = urlsplit(sys.argv[1]).netloc
in_progress = 0
lock = threading.Lock()


def get(kind: str, url: str, waiting: int) -> None:
    global in_progress
    sent, clock = time.time(), time.perf_counter()
    status: int | str
    size = 0
    try:
        connection = http.client.HTTPConnection(address, timeout=TIMEOUT_S)
        connection.request("GET", url, headers={"Accept": "text/html", "Host": HOST})
        response = connection.getresponse()
        size = len(response.read())
        status = response.status
        connection.close()
    except (OSError, http.client.HTTPException) as error:
        status = type(error).__name__
    ms = round((time.perf_counter() - clock) * 1000, 1)
    line = {"t": round(sent, 2), "kind": kind, "status": status, "ms": ms, "bytes": size, "waiting": waiting}
    line["url"] = url
    with lock:
        in_progress -= 1
        print(json.dumps(line), flush=True)


start = time.perf_counter()
for number, line in enumerate(Path(sys.argv[2]).read_text().splitlines()):
    time.sleep(max(0.0, start + number / RATE - time.perf_counter()))
    kind, _, url = line.partition("\t")
    with lock:
        waiting = in_progress
        in_progress += 1
    threading.Thread(target=get, args=(kind, url, waiting), daemon=True).start()
print("ran out of requests", file=sys.stderr)
