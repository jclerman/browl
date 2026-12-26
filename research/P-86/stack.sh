#!/usr/bin/env bash
# Run Docker Compose on P-86's throwaway stack: project browl-p86 (containers browl-p86-*, volumes browl-p86_*), port
# 8086, from the images browl-p86-app and browl-p86-fuseki (README, "Setup"), with the packaged compose file and its
# defaults but for sign-in off and a GC log of Fuseki's (/tmp/gc.log in its container). Other stacks aren't touched.
# FUSEKI_HEAP and FUSEKI_MEM_LIMIT, if set, are the compose file's.
# Usage (any directory): research/P-86/stack.sh <compose command...>
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd -P)
tmp=$(mktemp -d -t browl-p86.XXXXXX)
trap '/bin/rm -rf "$tmp"' EXIT
printf 'BASE_URL=http://localhost:8086/\nAUTH_DISABLED=true\n' > "$tmp/env"
cat > "$tmp/override.yml" <<YAML
services:
  app: {image: browl-p86-app}
  sandbox: {image: browl-p86-app}
  jobs-init: {image: browl-p86-app}
  fuseki:
    image: browl-p86-fuseki
    environment:
      JDK_JAVA_OPTIONS: -Xmx${FUSEKI_HEAP:-1g} -XX:MaxDirectMemorySize=128m -Xlog:gc:file=/tmp/gc.log:time,uptime
YAML
export BROWL_ENV_FILE=$tmp/env BROWL_PORT=8086
docker compose --project-directory "$tmp" -f "$HERE/../../browl/deploy/docker-compose.yml" -f "$tmp/override.yml" \
  -p browl-p86 "$@"
