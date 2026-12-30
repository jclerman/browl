#!/usr/bin/env bash
# Run a browl of this checkout's code (serve.py) on the Mac itself, with its own Fuseki, and load an ontology into it
# with the admin upload, without a reasoner.
#
#   research/P-89/stack.sh load NAME PORT FILE   # Fuseki on PORT + 1000, the app on PORT, both kept running
#   research/P-89/stack.sh app NAME PORT         # the app alone, again: e.g. with P89_THREADS set
#   research/P-89/stack.sh stop NAME [app]       # both, or the app alone
#
# P89_DIR: where the stacks' data goes, with fuseki-app in it: /opt/fuseki of docker/fuseki's image. Needs `make jena`,
# `make robot-jar`, and JAVA_HOME, a Java 21.
set -euo pipefail
root=$(cd "$(dirname "$0")/../.." && pwd -P)
command=$1 name=$2
dir=$P89_DIR/$name
python=${P89_PYTHON:-$(cd "$root" && poetry env info -e)}

start_app() {
  local port=$1
  env BASE_URL="http://localhost:$port/" AUTH_DISABLED=true PAGE_CACHE_SIZE=0 DATA_DIR="$dir/data" \
    FUSEKI_URL="http://127.0.0.1:$((port + 1000))" FUSEKI_BASE="$dir/fuseki" ROBOT_JAR="$root/.cache/robot.jar" \
    JENA_HOME="$root/.cache/jena" PYTHONPATH="$root" \
    "$python" -m uvicorn --app-dir "$root/research/P-89" --host 127.0.0.1 --port "$port" --no-access-log serve:app \
    >> "$dir/app.log" 2>&1 &
  echo $! > "$dir/app.pid"
  for _ in $(seq 60); do
    curl -fsS "http://localhost:$port/_browl/health" > /dev/null 2>&1 && return
    sleep 0.5
  done
  echo "the app didn't start: see $dir/app.log" >&2
  return 1
}

stop() {
  [ ! -e "$dir/$1.pid" ] && return
  local pid
  pid=$(cat "$dir/$1.pid")
  kill "$pid" 2> /dev/null || true
  while kill -0 "$pid" 2> /dev/null; do sleep 0.2; done
  /bin/rm "$dir/$1.pid"
}

case $command in
  load)
    port=$3 file=$4
    mkdir -p "$dir/data" "$dir/fuseki"
    app=$P89_DIR/fuseki-app
    sed "s|/opt/fuseki/|$app/|" "$app/log4j2.properties" > "$dir/log4j2.properties"
    FUSEKI_BASE=$dir/fuseki FUSEKI_HOST=127.0.0.1 FUSEKI_PORT=$((port + 1000)) \
      "$JAVA_HOME/bin/java" -Xmx1g -XX:MaxDirectMemorySize=128m "-Dlog4j2.configurationFile=$dir/log4j2.properties" \
      -cp "$app/fuseki-server.jar" org.apache.jena.fuseki.main.cmds.FusekiServerUICmd "--jetty=$app/jetty.xml" \
      "--base=$app/no-ui" "--shiro=$app/shiro.ini" --set=arq:httpServiceAllowed=false > "$dir/fuseki.log" 2>&1 &
    echo $! > "$dir/fuseki.pid"
    until curl -fsS "http://127.0.0.1:$((port + 1000))/\$/ping" > /dev/null 2>&1; do sleep 0.5; done
    start_app "$port"
    code=$(curl -sS -o /dev/null -w '%{http_code}' -F reasoner=none -F "ontology=@$file" \
      "http://localhost:$port/_browl/admin/upload")
    [ "$code" = 303 ] || { echo "upload refused: HTTP $code" >&2; exit 1; }
    ;;
  app) start_app "$3" ;;
  stop)
    stop app
    [ "${3:-}" = app ] || stop fuseki
    ;;
esac
