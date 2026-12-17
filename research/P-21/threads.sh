#!/usr/bin/env bash
# CPU of each thread of the app's uvicorn process (PID 1 in browl-p21-app-1) over a window, % of one core, busiest first:
# whether one thread (the event loop, which holds the GIL for Python work) is at 100%.
# Usage: research/P-21/threads.sh SECONDS
set -euo pipefail
snap() {
  docker exec browl-p21-app-1 sh -c 'for t in /proc/1/task/*; do
    printf "%s %s %s\n" "${t##*/}" "$(cut -d" " -f14,15 "$t/stat")" "$(cat "$t/comm")"; done'
}
a=$(snap)
sleep "$1"
b=$(snap)
python3 - "$1" "$a" "$b" <<'PY'
import sys
secs = float(sys.argv[1])
def parse(text):
    out = {}
    for line in text.splitlines():
        tid, u, s, *name = line.split()
        out[tid] = (int(u) + int(s), " ".join(name))
    return out
a, b = parse(sys.argv[2]), parse(sys.argv[3])
rows = sorted(((b[t][0] - a[t][0]) / 100 / secs * 100, t, b[t][1]) for t in b if t in a)[::-1]
print(f"threads {len(b)}, total {sum(r[0] for r in rows):.0f}%:", ", ".join(f"{t} {n} {c:.0f}%" for c, t, n in rows[:8]))
PY
