#!/usr/bin/env bash
# Check a running Compose stack of browl's images, as scripts/run-stack-checks.sh starts it. Usage:
# scripts/check-stack.sh VERSION, the version the app must report. Stops Fuseki at the end.

set -euo pipefail
cd "$(dirname "$0")/.."

if [ $# -ne 1 ]; then
    echo "usage: $0 VERSION" >&2
    exit 2
fi
version=$1

# The app's published port, which BROWL_PORT sets.
app="http://localhost:$(docker compose port app 8000 | sed 's/.*://')"

# Each check's output in a group of its own in GitHub's log.
group=''
check() {
    if [ -n "${GITHUB_ACTIONS:-}" ]; then
        if [ -n "$group" ]; then echo "::endgroup::"; fi
        echo "::group::$1"
        group=$1
    else
        echo "== $1"
    fi
}

# The app's own health check passes even when Fuseki is down, so check that it reaches Fuseki.
check "Check that the app reaches Fuseki"
curl -fsS "$app/_browl/health" | jq -e '.fuseki == "up"'

# The version the image was built with, not the Dockerfile's default.
check "Check the app's version"
reported=$(curl -fsS "$app/_browl/api/v1/info" | jq -r .version)
if [ "$reported" != "$version" ]; then
    echo "The app reports version $reported, not $version" >&2
    exit 1
fi
echo "$reported"

check "Check Java and the tools in the images"
docker compose exec -T app sh -c \
    'test -d "$JAVA_HOME" && java -version && test -f "$ROBOT_JAR" && "$JENA_HOME/bin/tdb2.tdbloader" --version'
docker compose exec -T fuseki java -version

# #384: tests/test_compose.py checks the limits' values, in the resolved configuration.
check "Check that every service's log is capped"
for service in $(docker compose config --services); do
    docker inspect "$(docker compose ps -aq "$service")" | jq -e '.[0].HostConfig.LogConfig
      | .Type == "json-file" and .Config["max-size"] != null and .Config["max-file"] != null'
done

# P-30: ROBOT and the OFN lister run in the sandbox, which has no network (no DNS either), none of the app's files but
# the jobs volume, none of its settings, and the hardening the compose file gives it. Each network check passes only
# on the error it expects.
check "Check the sandbox's isolation"
docker inspect "$(docker compose ps -q sandbox)" | jq -e '.[0] | .Config.User == "10001:10001"
  and (.HostConfig | .NetworkMode == "none" and .ReadonlyRootfs and .CapDrop == ["ALL"]
    and .SecurityOpt == ["no-new-privileges:true"] and .PidsLimit > 0 and .Tmpfs["/tmp"] != null)'
# P-64: the jobs volume read-only, but for its outbox/, a read-write mount of its subpath. Only the subpath mount is
# in HostConfig.Mounts (the other is a bind), and .Mounts shows both with the volume's root as their source.
docker inspect "$(docker compose ps -q sandbox)" | jq -e '.[0]
  | (.Mounts | (map(select(.Destination == "/data/uploads")) | length == 1 and .[0].RW == false)
    and (map(select(.Destination == "/data/uploads/outbox")) | length == 1 and .[0].RW == true))
  and (.HostConfig.Mounts | map(select(.Target == "/data/uploads/outbox"))
    | length == 1 and .[0].VolumeOptions.Subpath == "outbox")'
docker compose exec -T sandbox python -c '
import socket
try:
    socket.getaddrinfo("fuseki", 3030)
except socket.gaierror:
    raise SystemExit(0)
raise SystemExit("fuseki resolved")'
docker compose exec -T sandbox python -c '
import errno, socket
try:
    socket.create_connection(("1.1.1.1", 443), 5)
except OSError as error:
    raise SystemExit(0 if error.errno == errno.ENETUNREACH else f"unexpected error: {error!r}")
raise SystemExit("connected")'
docker compose exec -T app test -f /data/state.sqlite3
docker compose exec -T sandbox sh -c 'test "$(ls -A /data)" = uploads && test -z "$(ls -A /fuseki)"'
environment=$(docker compose exec -T sandbox env)
if grep -E '^(BASE_URL|AUTH_DISABLED|OIDC_|SEED_ADMINS|SANDBOX_SOCKET)=' <<< "$environment"; then
    exit 1
fi

# The control: run in the app's container, ROBOT's imports reach their targets, so the next check can see a leak.
check "Check that ROBOT's imports reach their targets without the sandbox"
docker compose exec -T app python - --unsandboxed < docker/sandbox-check.py

# ROBOT and the OFN lister work in the sandbox, and ROBOT's imports reach nothing (docker/sandbox-check.py).
check "Check the tools in the sandbox"
docker compose exec -T app python - < docker/sandbox-check.py

# Fuseki's admin protocol is open to anything that reaches it, so its port must stay inside the Compose network.
check "Check that Fuseki isn't reachable from the host"
test -z "$(docker port "$(docker compose ps -q fuseki)")"
if curl -fsS --max-time 5 'http://localhost:3030/$/ping'; then
    exit 1
fi

# Fuseki is only on an internal network, so a SPARQL `SERVICE` request gets nowhere even if allowed. Each check passes
# only on the error it expects: no name resolves outside the Compose network, and no address is routed.
check "Check that Fuseki reaches nothing outside the Compose network"
status=0
docker compose exec -T fuseki curl -sS --max-time 5 -o /dev/null https://example.org || status=$?
test "$status" -eq 6
status=0
docker compose exec -T fuseki curl -sS --max-time 5 -o /dev/null http://1.1.1.1 || status=$?
test "$status" -eq 7

# O-9: Fuseki records registered datasets in its volume, so they survive a restart. Registered from the app's
# container, as the app will register its stores (DESIGN.md §2.4).
check "Check that a registered dataset survives a Fuseki restart"
docker compose exec -T app curl -fsS -X POST --data 'dbName=ci-check&dbType=tdb2' 'http://fuseki:3030/$/datasets'
docker compose restart fuseki
docker compose up -d --no-build --wait --wait-timeout 120
docker compose exec -T app curl -fsS 'http://fuseki:3030/$/datasets/ci-check'

# U-16: with Fuseki down the app stays up, to serve its "not available" page; its health route still answers 200.
check "Check that the app stays healthy, reporting Fuseki down, when Fuseki stops"
docker compose stop fuseki
curl -fsS "$app/_browl/health" | jq -e '.fuseki == "down"'
docker compose exec -T app curl -fsS http://localhost:8000/_browl/health

# The health route's JSON, above, ends without a newline.
echo
if [ -n "$group" ]; then echo "::endgroup::"; fi
echo "All checks passed"
