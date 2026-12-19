#!/usr/bin/env bash
# Run Docker Compose on one of this comparison's stacks: Jena/Fuseki 6.2.0 (main at e1471b5) or 6.4.0 (fuseki-6.4.0 at
# c7de7b6), each with one ontology loaded, as P-21's browl-p21.sh does for its stack. Compose project
# browl-j<version>-<onto> (volumes browl-j62-ub_* etc.), app on its own port, sign-in off, the page cache off
# (PAGE_CACHE_SIZE=0, so every page reaches Fuseki). The developer's own stack (project browl) and other studies'
# (browl-p21, browl-s5-*) are untouched.
# Images are built from a clean export of each commit (BROWL_SRC62, BROWL_SRC64; see README) and tagged
# browl-jena<version>-<service>, shared by both ontologies' projects. Fuseki keeps browl's settings (1 GiB heap,
# -XX:MaxDirectMemorySize=128m, the image's jetty.xml) and adds a GC log (/tmp/gc.log in its container), as S-6 does.
# FUSEKI_IMAGE, if set, is Fuseki's image instead (e.g. the Java 25 variant; README).
# Usage (any directory): research/jena-6.4.0/stack.sh <62|64> <ub|nc> <compose command...>
#   research/jena-6.4.0/stack.sh 62 ub build
#   research/jena-6.4.0/stack.sh 64 nc up -d --wait
set -euo pipefail
v=$1 onto=$2
shift 2
case $v in
  62) src=${BROWL_SRC62:?export of e1471b5} ;;
  64) src=${BROWL_SRC64:?export of c7de7b6} ;;
  *) echo "version must be 62 or 64" >&2; exit 2 ;;
esac
case $onto in
  ub) port=8${v}1 ;;
  nc) port=8${v}2 ;;
  *) echo "ontology must be ub or nc" >&2; exit 2 ;;
esac
tmp=$(mktemp -d -t browl-jena.XXXXXX)
trap 'rm -rf "$tmp"' EXIT
printf 'BASE_URL=http://localhost:%s/\nAUTH_DISABLED=true\nPAGE_CACHE_SIZE=0\n' "$port" > "$tmp/env"
{
  echo "services:"
  for s in app sandbox jobs-init; do printf '  %s:\n    image: browl-jena%s-%s\n' "$s" "$v" "$s"; done
  printf '  fuseki:\n    image: %s\n' "${FUSEKI_IMAGE:-browl-jena$v-fuseki}"
  echo "    environment:"
  echo "      JDK_JAVA_OPTIONS: -Xmx1g -XX:MaxDirectMemorySize=128m -Xlog:gc:file=/tmp/gc.log:uptime"
} > "$tmp/override.yml"
export BROWL_ENV_FILE=$tmp/env BROWL_PORT=$port
docker compose --project-directory "$src" -f "$src/docker-compose.yml" -f "$tmp/override.yml" -p "browl-j$v-$onto" "$@"
