# The browl app: Python, Java 21 for the in-process OWLAPI (JPype), ROBOT, and Jena's TDB2 loader (DESIGN.md §2.1).

# The base image of every stage below, pinned by digest too, so a release's base is reproducible. Dependabot updates
# both (.github/dependabot.yml); it reads only a literal FROM, so not an ARG.
FROM python:3.12.16-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS base

# Pinned downloads, checked against checksums recorded here when the pins were chosen.
FROM base AS downloads
ARG ROBOT_VERSION=v1.9.11
ARG ROBOT_SHA256=53cd275c8e4c0dad1fc2c1c34174876795cd7d6b6926e1444adcbb0cb3c7ab26
ARG JENA_VERSION=6.2.0
ARG JENA_SHA512=2b467d2ff940c207aea935e012ecbb0f0ab3e6bf59b3fc4b3fbc6cf9cea11f1428e97882ec078a5ffc57e114e0f5c88ea98c4575e687cc1dd232f99324b7b2a2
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

FROM python-deps AS wheel
COPY README.md LICENSE ./
COPY browl ./browl
# Here, after the dependencies, since it changes at every commit. .git isn't sent, so `make up` passes the version
# (docs/CODING-STANDARDS.md, Versions); the default is wrong on purpose, so a build without it says so.
ARG BROWL_VERSION=0.0.0+unknown
RUN POETRY_DYNAMIC_VERSIONING_BYPASS=${BROWL_VERSION} poetry build --format wheel

FROM base
# Java 21 (Jena 6 needs it) from Debian, which backports its security fixes; curl is for the container health check;
# Jena's bulk loader for large ontologies (tdb2.xloader) needs jq.
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl jq openjdk-21-jre-headless \
    && rm -rf /var/lib/apt/lists/* \
    && ln -s "$(dirname "$(dirname "$(readlink -f "$(command -v java)")")")" /usr/lib/jvm/java-21
# One UID for the app, Fuseki and the sandbox: the app's loader writes the TDB2 stores that Fuseki then opens and
# deletes, and only the app's user can use the sandbox's socket. Mount points are made here, so a new named volume
# mounted on one is owned by browl.
RUN useradd --uid 10001 --user-group --create-home browl \
    && mkdir -p /data/uploads /fuseki /sandbox \
    && chown browl:browl /data /data/uploads /fuseki /sandbox

COPY --from=downloads /robot.jar /opt/robot/robot.jar
COPY --from=downloads /jena /opt/jena
COPY --from=python-deps /app/.venv /app/.venv
# Mounted, not copied, so the wheel itself isn't left in a layer.
RUN --mount=type=bind,from=wheel,source=/app/dist,target=/tmp/dist \
    /app/.venv/bin/pip install --no-cache-dir --no-deps /tmp/dist/*.whl

# JAVA_HOME is the link made above, since Debian names the JVM's directory after its own architecture names.
# ROBOT_JAR and JENA_HOME match the settings' defaults; set here as well so the image says where its tools are.
ENV JAVA_HOME=/usr/lib/jvm/java-21 \
    PATH=/app/.venv/bin:${PATH} \
    PYTHONUNBUFFERED=1 \
    ROBOT_JAR=/opt/robot/robot.jar \
    JENA_HOME=/opt/jena
WORKDIR /app
USER browl
EXPOSE 8000
# One worker process (DESIGN.md §2.1).
CMD ["uvicorn", "browl.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
