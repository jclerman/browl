FROM eclipse-temurin:21-jdk-jammy
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates git time python3 python3-pip procps xz-utils zstd \
 && rm -rf /var/lib/apt/lists/* && pip3 install --no-cache-dir rdflib==7.1.1
RUN useradd -m bench
USER bench
RUN curl -sSfL https://raw.githubusercontent.com/leanprover/elan/master/elan-init.sh -o /tmp/elan-init.sh \
 && sh /tmp/elan-init.sh -y --default-toolchain leanprover/lean4:v4.36.0 --no-modify-path && rm /tmp/elan-init.sh
ENV PATH=/home/bench/.elan/bin:$PATH
WORKDIR /home/bench
RUN elan toolchain install leanprover/lean4:v4.36.0 && elan default leanprover/lean4:v4.36.0 && lean --version && lake --version
