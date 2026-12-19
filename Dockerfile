# The browl app: Python, Java 21 for the in-process OWLAPI (JPype), ROBOT, and Jena's TDB2 loader (DESIGN.md §2.1).

# The base image of every stage below, pinned by digest too, so a release's base is reproducible. Dependabot updates
# both (.github/dependabot.yml); it reads only a literal FROM, so not an ARG.
FROM python:3.12.16-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS base

# Pinned downloads, checked against checksums recorded here when the pins were chosen. Jena's SHA-512 is the one Apache
# publishes beside the release (archive.apache.org/dist/jena/binaries), checked then against the tarball and its
# signature (Jena's KEYS); Maven Central serves the same bytes but no SHA-512. Fuseki's image pins the same release.
FROM base AS downloads
ARG ROBOT_VERSION=v1.9.11
ARG ROBOT_SHA256=53cd275c8e4c0dad1fc2c1c34174876795cd7d6b6926e1444adcbb0cb3c7ab26
ARG JENA_VERSION=6.4.0
ARG JENA_SHA512=3b4a22a755b19dea841ee2b7ab59c62d32bd9a458a2fedbda29911b11cb64ed8c4752627448da738497ad902c0068fb81097bb6cbb8ce7a4509dedc02bfefa90
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*
RUN curl -fsSL -o /robot.jar "https://github.com/ontodev/robot/releases/download/${ROBOT_VERSION}/robot.jar" \
    && echo "${ROBOT_SHA256}  /robot.jar" | sha256sum -c -
# Maven Central: every release, served from a CDN.
RUN curl -fsSL -o /jena.tar.gz \
        "https://repo1.maven.org/maven2/org/apache/jena/apache-jena/${JENA_VERSION}/apache-jena-${JENA_VERSION}.tar.gz" \
    && echo "${JENA_SHA512}  /jena.tar.gz" | sha512sum -c - \
    && mkdir /jena \
    && tar -xzf /jena.tar.gz -C /jena --strip-components=1 \
    && rm -rf /jena/javadoc /jena/src-examples

# A virtualenv with the locked runtime dependencies only, which the final image copies, then installs browl's wheel
# into: browl's code and version change far more often than the dependencies, so only that small layer changes.
FROM base AS python-deps
ENV POETRY_NO_INTERACTION=1 POETRY_VIRTUALENVS_IN_PROJECT=true
RUN pip install --no-cache-dir poetry==2.5.1
WORKDIR /app
COPY pyproject.toml poetry.lock ./
# Also installs the versioning plugin (pyproject.toml) for `poetry build`.
RUN poetry install --only main --no-root

# Java 21 (Jena 6 needs it) from Debian, which backports its security fixes, cut down by jlink to the modules ROBOT,
# the OWLAPI and Jena use: about 115 MB, not the JRE package's 200 (#266). The modules are those Java 21's jdeps
# reports, plus jdk.crypto.ec and jdk.zipfs, loaded only as services; after changing them, run the whole suite against
# the image, since a missing module shows only when its classes load:
#   jdeps --multi-release 21 --ignore-missing-deps --print-module-deps robot.jar "$JENA_HOME"/lib/*.jar
# The runtime is in no Debian package; Docker Scout still finds it, as upstream OpenJDK, from its `release` file. The
# Debian package's exact version is recorded beside it for reference (a label's value can't come from a command). Its
# trust store is OpenJDK's bundled cacerts, not Debian's ca-certificates-java; Java makes no
# TLS connections in browl today. `--strip-debug` needs objcopy (binutils); the CDS archive lets JVMs share the JDK's
# class metadata.
FROM base AS java
RUN apt-get update \
    && apt-get install -y --no-install-recommends binutils openjdk-21-jdk-headless \
    && rm -rf /var/lib/apt/lists/*
RUN jlink --strip-debug --no-header-files --no-man-pages --generate-cds-archive --output /opt/java \
        --add-modules java.base,java.compiler,java.desktop,java.naming,java.net.http,java.rmi,java.scripting \
        --add-modules java.security.jgss,java.security.sasl,java.sql,java.xml.crypto,jdk.management,jdk.unsupported \
        --add-modules jdk.crypto.ec,jdk.zipfs \
    && dpkg-query -W -f='${Package} ${Version}\n' openjdk-21-jdk-headless > /opt/java/DEBIAN-PACKAGE

FROM python-deps AS wheel
COPY README.md LICENSE ./
COPY browl ./browl
# Here, after the dependencies, since it changes at every commit. .git isn't sent, so `make up` passes the version
# (docs/CODING-STANDARDS.md, Versions); the default is wrong on purpose, so a build without it says so.
ARG BROWL_VERSION=0.0.0+unknown
RUN POETRY_DYNAMIC_VERSIONING_BYPASS=${BROWL_VERSION} poetry build --format wheel

FROM base
# curl is for the container health check; Jena's bulk loader for large ontologies (tdb2.xloader) needs jq.
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl jq \
    && rm -rf /var/lib/apt/lists/*
# One UID for the app, Fuseki and the sandbox: the app's loader writes the TDB2 stores that Fuseki then opens and
# deletes, and only the app's user can use the sandbox's socket. Mount points are made here, so a new named volume
# mounted on one is owned by browl.
RUN useradd --uid 10001 --user-group --create-home browl \
    && mkdir -p /data/uploads /fuseki /sandbox \
    && chown browl:browl /data /data/uploads /fuseki /sandbox

COPY --from=java /opt/java /opt/java
COPY --from=downloads /robot.jar /opt/robot/robot.jar
COPY --from=downloads /jena /opt/jena
COPY --from=python-deps /app/.venv /app/.venv
# Mounted, not copied, so the wheel itself isn't left in a layer.
RUN --mount=type=bind,from=wheel,source=/app/dist,target=/tmp/dist \
    /app/.venv/bin/pip install --no-cache-dir --no-deps /tmp/dist/*.whl

# JPype finds the JVM through JAVA_HOME; ROBOT, Jena's scripts and the sandbox run `java` from it or the PATH.
# ROBOT_JAR and JENA_HOME match the settings' defaults; set here as well so the image says where its tools are.
ENV JAVA_HOME=/opt/java \
    PATH=/app/.venv/bin:/opt/java/bin:${PATH} \
    PYTHONUNBUFFERED=1 \
    ROBOT_JAR=/opt/robot/robot.jar \
    JENA_HOME=/opt/jena
WORKDIR /app
USER browl
EXPOSE 8000
# One worker process (DESIGN.md §2.1).
CMD ["uvicorn", "browl.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
