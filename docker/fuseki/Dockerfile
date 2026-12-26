# Fuseki for browl: the admin protocol on, the web UI off (DESIGN.md §2.4).

# The base image of both stages below, pinned by digest too, as the app's (../../Dockerfile).
FROM debian:trixie-20261123-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0 AS base

FROM base AS downloads
# Jena's release, as the app's (../../Dockerfile, which says where the SHA-512 comes from).
ARG FUSEKI_VERSION=6.4.0
ARG FUSEKI_SHA512=ffa1b2253e956f31f08af0dbd5f1f714b50dd4d1a44a2c8a15f559af74e6eefa76c2a338e95d9ca6f4e915db34838eea6ac6d586ddf5f4ee45b6eb5ade38d2ea
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*
# Maven Central: every release, served from a CDN.
RUN curl -fsSL -o /fuseki.tar.gz \
        "https://repo1.maven.org/maven2/org/apache/jena/apache-jena-fuseki/${FUSEKI_VERSION}/apache-jena-fuseki-${FUSEKI_VERSION}.tar.gz" \
    && echo "${FUSEKI_SHA512}  /fuseki.tar.gz" | sha512sum -c - \
    && tar -xzf /fuseki.tar.gz --strip-components=1 "apache-jena-fuseki-${FUSEKI_VERSION}/fuseki-server.jar"

FROM base
# Java 21 (Jena 6 needs it) from Debian, which backports its security fixes; curl is for the container health check.
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl openjdk-21-jre-headless \
    && rm -rf /var/lib/apt/lists/*
# The same UID as the app, which writes the stores Fuseki opens and deletes.
RUN useradd --uid 10001 --user-group --create-home fuseki \
    && mkdir -p /fuseki /opt/fuseki/no-ui \
    && chown fuseki:fuseki /fuseki
COPY --from=downloads /fuseki-server.jar /opt/fuseki/
COPY shiro.ini jetty.xml log4j2.properties /opt/fuseki/

# FUSEKI_BASE holds the registered datasets' configuration and, under databases/, their TDB2 stores.
# The heap is set by browl/deploy/docker-compose.yml, through JDK_JAVA_OPTIONS (which the java launcher reads itself).
ENV FUSEKI_BASE=/fuseki
USER fuseki
EXPOSE 3030
# FusekiServerUICmd is the server command with the admin protocol, which comes with the UI; an empty static-content
# directory (--base) leaves the UI out. On running out of heap, Fuseki exits so the container restarts, instead of
# carrying on unable to answer queries. jetty.xml sets the address and port, and pools the output buffer as Jena does
# since 6.3.0 (GH-4084, S-6); it stays only for the address and port (#319). arq:httpServiceAllowed=false turns off
# SPARQL SERVICE, so no query can make Fuseki send requests elsewhere; browl's queries don't use it. log4j2.properties
# logs queries by name (FUSEKI_LOG_QUERIES); it's set here, as a deployment's JDK_JAVA_OPTIONS replaces the image's.
CMD ["java", "-XX:+ExitOnOutOfMemoryError", "-Dlog4j2.configurationFile=/opt/fuseki/log4j2.properties", \
     "-cp", "/opt/fuseki/fuseki-server.jar", \
     "org.apache.jena.fuseki.main.cmds.FusekiServerUICmd", \
     "--jetty=/opt/fuseki/jetty.xml", "--base=/opt/fuseki/no-ui", "--shiro=/opt/fuseki/shiro.ini", \
     "--set=arq:httpServiceAllowed=false"]
