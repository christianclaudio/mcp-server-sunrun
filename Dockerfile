# Multi-stage build for mcp-server-sunrun
# Produces a minimal runtime image (~150MB) with no dev tooling.
#
# The base image is the Docker Official python image pulled from Docker Hub,
# pinned by its multi-arch index digest. Dependabot's docker ecosystem keeps the
# digest current.
# No `# syntax=` line: the Dockerfile uses only features of BuildKit's built-in
# frontend, so no frontend image is pulled.

# FastMCP's October 2026 certificate authority incident notice says to update the
# container's OS trust store: older base images ship a ca-certificates that predates the fix.
# Debian shipped 20250419+deb13u1 in trixie-security. Both stages upgrade the package and
# fail the build if the installed version is older than this floor, so a base image change
# cannot drop the fix. The builder does it before any pip runs, because pip trusts the OS
# store as well as its bundled certifi.
# https://github.com/PrefectHQ/fastmcp/pull/5945 (notice) and
# https://security-tracker.debian.org/tracker/DSA-6572-1 (Debian floor)
ARG CA_CERTIFICATES_FLOOR=20250419+deb13u1

# ─── Stage 1: Builder ─────────────────────────────────────────────────────────
FROM python:3.15-slim-trixie@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e AS builder

ARG CA_CERTIFICATES_FLOOR
RUN apt-get update && \
    apt-get install -y --no-install-recommends --only-upgrade ca-certificates && \
    rm -rf /var/lib/apt/lists/* && \
    installed="$(dpkg-query -W -f='${Version}' ca-certificates)" && \
    { dpkg --compare-versions "$installed" ge "$CA_CERTIFICATES_FLOOR" || \
      { echo "ca-certificates $installed is older than the floor $CA_CERTIFICATES_FLOOR" >&2; exit 1; }; }

WORKDIR /app

# Install build deps in a virtualenv so we can copy it cleanly
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY docker/pip-bootstrap.txt docker/uv-bootstrap.txt docker/build-backend.txt /tmp/
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src/ src/

# The build context has no .git, so uv-dynamic-versioning cannot read the tag and
# falls back to 0.0.0. Release builds pass the tag version, for example
# --build-arg UV_DYNAMIC_VERSIONING_BYPASS=1.3.1 (an unset or empty value keeps 0.0.0).
ARG UV_DYNAMIC_VERSIONING_BYPASS
ENV UV_DYNAMIC_VERSIONING_BYPASS=${UV_DYNAMIC_VERSIONING_BYPASS}

# The pinned pip bootstrap updates the certificates pip bundles, per FastMCP's October 2026 certificate
# authority incident notice. This image installs with pip, not uv, so pip carries the floor.
# https://github.com/PrefectHQ/fastmcp/blob/main/SECURITY.md#certificate-authority-incident-october-2026
# The bootstrap installs pip from a hash-pinned wheel (docker/pip-bootstrap.txt, --require-hashes),
# so it does not depend on the TLS trust of the base image's older pip and certifi; the maintainer
# who raises the pip floor updates that pin and its sha256. Dependabot bumps docker/pip-bootstrap.txt.
#
# Runtime dependencies come from uv.lock, so the image runs the versions CI tests. uv, hash-pinned
# in docker/uv-bootstrap.txt and installed to /tmp/uv outside the venv (the runtime image gets no
# uv), only exports the lock: the base dependencies, with no extras and not the project, as a
# requirements file with a hash for every package. --locked fails the build if uv.lock is out of
# date with pyproject.toml. pip installs that file in hash-checking mode. The project build backend
# (hatchling, uv-dynamic-versioning, and their transitive deps) is hash-pinned in
# docker/build-backend.txt and installed with --require-hashes --only-binary=:all: to
# /tmp/build-backend, outside the venv, and is on PYTHONPATH only for
# `pip install --no-deps --no-build-isolation .`. The runtime image copies only the venv, so it
# gets the project and its runtime dependencies but no build backend. Neither runtime nor build
# dependencies are resolved from PyPI by version range at build time.
# https://docs.astral.sh/uv/concepts/projects/export/ and
# https://pip.pypa.io/en/stable/topics/secure-installs/
# https://pip.pypa.io/en/stable/cli/pip_install/ (--no-build-isolation, --require-hashes)
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r /tmp/pip-bootstrap.txt && \
    pip install --no-cache-dir --require-hashes --only-binary=:all: --target /tmp/uv -r /tmp/uv-bootstrap.txt && \
    /tmp/uv/bin/uv export --locked --no-dev --no-emit-project --format requirements.txt \
        -o /tmp/requirements.txt && \
    pip install --no-cache-dir --require-hashes --only-binary=:all: -r /tmp/requirements.txt && \
    pip install --no-cache-dir --require-hashes --only-binary=:all: --target /tmp/build-backend \
        -r /tmp/build-backend.txt && \
    PYTHONPATH=/tmp/build-backend pip install --no-cache-dir --no-deps --no-build-isolation .

# ─── Stage 2: Runtime ─────────────────────────────────────────────────────────
FROM python:3.15-slim-trixie@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e AS runtime

# MCP Registry ownership check for the OCI package: must equal server.json "name".
# https://modelcontextprotocol.io/registry/package-types#docker%2Foci-images
LABEL io.modelcontextprotocol.server.name="io.github.christianclaudio/sunrun"

# OS trust store update and floor check, the same as the builder (see CA_CERTIFICATES_FLOOR).
ARG CA_CERTIFICATES_FLOOR
RUN apt-get update && \
    apt-get install -y --no-install-recommends --only-upgrade ca-certificates && \
    rm -rf /var/lib/apt/lists/* && \
    installed="$(dpkg-query -W -f='${Version}' ca-certificates)" && \
    { dpkg --compare-versions "$installed" ge "$CA_CERTIFICATES_FLOOR" || \
      { echo "ca-certificates $installed is older than the floor $CA_CERTIFICATES_FLOOR" >&2; exit 1; }; }

# Security: run as non-root
RUN useradd --create-home --shell /bin/bash mcp
USER mcp
WORKDIR /home/mcp

# Copy the pre-built virtualenv from builder
COPY --from=builder /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# Default transport is stdio, so no port is exposed
ENTRYPOINT ["sunrun-mcp"]

