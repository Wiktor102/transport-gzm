# syntax=docker/dockerfile:1.7
# ----------------------------------------------------------------------------
# Multi-stage Dockerfile for the GZM GTFS-RT MCP server.
#
# Stage 1 (builder) – compiles a fully-resolved dependency tree into a
#                     dedicated prefix so the runtime stage doesn't need
#                     compilers, headers, or pip.
# Stage 2 (runtime)  – python:3.12-slim with a non-root user, the resolved
#                     site-packages, the source, and a stdio entrypoint.
# ----------------------------------------------------------------------------

ARG PYTHON_VERSION=3.12

# --- Stage 1: dependency resolution -----------------------------------------
FROM python:${PYTHON_VERSION}-slim AS builder

# Build deps for cffi/transitive wheels that might need compilation.
# We use --no-cache to keep the build context small.
RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential gcc \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /build

# Install the project into an isolated prefix. We copy only pyproject.toml
# first so Docker can cache this layer until the deps change.
COPY pyproject.toml ./
COPY src ./src

# Create a stub README so pyproject's readme reference resolves; the real
# README is copied in the runtime stage.
RUN echo "# transport-gzm (build placeholder)" > README.md

RUN pip install --no-cache-dir --upgrade pip \
 && pip install --no-cache-dir --prefix=/install .

# --- Stage 2: runtime --------------------------------------------------------
FROM python:${PYTHON_VERSION}-slim AS runtime

# Create a non-root user for runtime. UID 10001 avoids collision with most
# host users (including the standard `ubuntu` user on 22.04+).
RUN groupadd --system --gid 10001 app \
 && useradd  --system --uid 10001 --gid app --create-home --shell /bin/false app

# Copy the resolved site-packages and the application source.
COPY --from=builder /install /usr/local
COPY src   /app/src
COPY pyproject.toml /app/
# COPY preserves host modes; source files can be 0600 on the build host,
# which the non-root app user (UID 10001) cannot read. Normalize perms.
RUN chmod -R a+rX /app/src /app/pyproject.toml

# Make the package importable via PYTHONPATH and provide a stable launcher.
ENV PYTHONPATH=/app/src \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    # Defaults — override at run time as needed.
    GZM_FEED_BASE_URL=https://gtfsrt.transportgzm.pl:5443/gtfsrt/gzm \
    GZM_HTTP_TIMEOUT=10 \
    GZM_CACHE_TTL=10 \
    GZM_MAX_VEHICLES=200 \
    GZM_MAX_TRIPS=200 \
    GZM_MAX_ALERTS=100 \
    LOG_LEVEL=INFO

WORKDIR /app

# Lightweight liveness check — runs `python -c "import transport_gzm"`.
# Not a full health check (that needs MCP traffic) but a useful CI signal.
RUN python -c "import transport_gzm; print('transport_gzm', transport_gzm.__version__)"

USER app

# MCP servers are usually launched as `docker run -i …` — the JSON-RPC
# channel is stdin/stdout. No EXPOSE / no port needed.
ENTRYPOINT ["python", "-m", "transport_gzm.server"]
