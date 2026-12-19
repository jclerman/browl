#!/usr/bin/env bash
# S-4's two bulk queries (P-3's pageload.py `bulk`) on a stack's Fuseki alone, with a given heap and JVM options: for
# the heap floor, GC detail and JFR (README). Empties the VM's page cache and recreates Fuseki with browl's setting
# (jetty.xml, -XX:MaxDirectMemorySize=128m) plus HEAP (default 1g), OPTS and, with JFR=1, a flight recording (profile
# settings) that is copied out when Fuseki stops, to $JFR_DIR (default the scratchpad's; not committed). Writes
# data/bulk/<label>.{yml,bulk.txt,gc.log,anon.txt} (not committed) and appends a JSON line to data/bulk/runs.jsonl: the
# results, whether both queries completed, OOM kills and restarts, the GC log's pauses by kind and largest heap after a
# pause, and the peak cgroup anon memory. A detailed GC log that OPTS writes to /tmp/gcd.log is copied to $JFR_DIR too.
# FUSEKI_IMAGE as stack.sh takes it. Usage (from the repo's root): research/jena-6.4.0/bulk.sh <62|64> <ub|nc> <label>
set -euo pipefail
v=$1 onto=$2 label=$3
HERE=research/jena-6.4.0
OUT=$HERE/data/bulk
mkdir -p "$OUT"
out=$OUT/$label
project=browl-j$v-$onto
C=$project-fuseki-1
for s in 62:ub 62:nc 64:ub 64:nc; do
  [ "$s" = "$v:$onto" ] || "$HERE/stack.sh" "${s%:*}" "${s#*:}" stop >/dev/null 2>&1
done
"$HERE/stack.sh" "$v" "$onto" stop app >/dev/null 2>&1
jfr=""
[ -z "${JFR:-}" ] || jfr="-XX:StartFlightRecording=settings=profile,filename=/tmp/rec.jfr"
{
  echo "services:"
  echo "  fuseki:"
  echo "    environment:"
  echo "      JDK_JAVA_OPTIONS: -Xmx${HEAP:-1g} -XX:MaxDirectMemorySize=128m ${OPTS:-} $jfr -Xlog:gc:file=/tmp/gc.log:uptime"
} > "$out.yml"
docker run --rm --privileged debian:trixie-20261104-slim sh -c 'sync; echo 3 > /proc/sys/vm/drop_caches'
"$HERE/stack.sh" "$v" "$onto" -f "$out.yml" up -d --wait --force-recreate --no-deps fuseki >/dev/null 2>&1
dataset=$(docker exec "$C" ls /fuseki/databases | sort -t- -k2 -n | tail -1)
# Fuseki's cgroup anon memory, every second, while the queries run.
( while :; do docker exec "$C" sh -c 'grep "^anon " /sys/fs/cgroup/memory.stat' 2>/dev/null | cut -d" " -f2; sleep 1; done ) \
  > "$out.anon.txt" &
sampler=$!
set +e
docker run --rm --network "${project}_default" -v "$PWD/research:/r:ro" "browl-jena$v-app" \
  python /r/P-3/pageload.py "$dataset" bulk > "$out.bulk.txt" 2>&1
rc=$?
set -e
kill $sampler
docker exec "$C" cat /tmp/gc.log > "$out.gc.log" 2>/dev/null || docker cp "$C:/tmp/gc.log" "$out.gc.log" || true
state=$(docker inspect -f '{{.State.OOMKilled}} {{.RestartCount}}' "$C")
if [ -n "$jfr" ]; then
  docker stop -t 60 "$C" >/dev/null
  docker cp "$C:/tmp/rec.jfr" "${JFR_DIR:-/private/tmp/claude-501/s/101123795213/scratchpad}/$label.jfr"
  docker cp "$C:/tmp/gc.log" "$out.gc.log"
fi
# A detailed GC log, if OPTS asked for one at /tmp/gcd.log: to the scratchpad with the recordings, as it's large.
docker cp "$C:/tmp/gcd.log" "${JFR_DIR:-/private/tmp/claude-501/s/101123795213/scratchpad}/$label.gcd.log" 2>/dev/null || true
python3 - "$label" "$v" "${HEAP:-1g}" "${OPTS:-}" "$rc" "$state" "$out" <<'PY' | tee -a "$OUT/runs.jsonl"
import json, re, sys
label, v, heap, opts, rc, state, out = sys.argv[1:]
gc = open(out + ".gc.log").read()
anon = [int(x) for x in open(out + ".anon.txt").read().split()]
bulk = [json.loads(x) for x in open(out + ".bulk.txt") if x.startswith("{")]
oom, restarts = state.split()
print(json.dumps({
    "label": label, "version": v, "heap": heap, "opts": opts, "rc": int(rc), "bulk": bulk,
    "pass": int(rc) == 0 and len(bulk) == 2, "oom_killed": oom == "true", "restarts": int(restarts),
    "young": len(re.findall(r"Pause Young \((?:Normal|Concurrent Start|Prepare Mixed)\)", gc)),
    "mixed": gc.count("Pause Young (Mixed)"), "full": gc.count("Pause Full"),
    "out_of_memory": "OutOfMemoryError" in open(out + ".bulk.txt").read(),
    "anon_max_mib": round(max(anon, default=0) / 2**20),
    "max_after_pause_mib": max((int(m) for m in re.findall(r"Pause (?:Young|Full) .*?->(\d+)M\(", gc)), default=0),
}))
PY
