# P-24b's profiler: py-spy, run beside the app's container in its PID namespace (profile.sh), and FlameGraph's
# flamegraph.pl, to draw py-spy's collapsed stacks as SVG. Both pinned.
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends perl curl ca-certificates \
  && rm -rf /var/lib/apt/lists/* \
  && pip install --no-cache-dir py-spy==0.4.4 \
  && curl -fsSL -o /usr/local/bin/flamegraph.pl \
    https://raw.githubusercontent.com/brendangregg/FlameGraph/41fee1f99f9276008b7cd112fca19dc3ea84ac32/flamegraph.pl \
  && chmod +x /usr/local/bin/flamegraph.pl
