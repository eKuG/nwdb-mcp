# nwdb-mcp: an MCP server that puts an agent-facing observability layer on top
# of a running nightswatchDB instance.
#
# The reviewer's recommendation: run everything in a container and test the MCP
# server end to end. This Dockerfile builds a self-contained image; the
# docker-compose.yml next to it runs nwdb-mcp against a nightswatchDB instance
# so the whole stack can be exercised with `docker compose up`.
#
# The image is built and exercised here: `docker compose build` then
# `docker compose run --rm mcp-test` (see docker-compose.yml). NOTE: the Docker
# VM needs generous memory — the nightswatchDB Rust build OOM'd at the default
# 8 GB; 16 GB builds cleanly.

# ---- stage 1: dependency build ------------------------------------------------
# The runtime image is Python 3.12-slim; the build stage installs the package
# and its dependencies into a wheel so the runtime stage stays small.
FROM python:3.12-slim AS builder

WORKDIR /build

# System deps for the build (pg8000 is pure-Python, but keep the toolchain
# available in case a dependency ever needs compiling).
RUN apt-get update \
    && apt-get install -y --no-install-recommends gcc \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml README.md ./
COPY src ./src

RUN pip install --upgrade pip build \
    && pip wheel --no-deps --wheel-dir /wheels . \
    && pip install --prefix=/install --no-warn-script-location .

# ---- stage 2: runtime ----------------------------------------------------------------
FROM python:3.12-slim

# ca-certificates for the OTLP/HTTP clients; no compiler in the runtime image.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY --from=builder /install /usr/local

# The e2e helper scripts run inside the container (compose's mcp-test service).
COPY scripts ./scripts

# Run as a non-root user.
RUN useradd --create-home --shell /usr/sbin/nologin mcp
USER mcp

# The server listens over stdio (MCP); no network ports are exposed by the
# server itself. It reaches nwdb over the network (NWDB_API_ADDR / NWDB_PG_ADDR).
ENV NWDB_API_ADDR="nightswatchdb:4320" \
    NWDB_PG_ADDR="nightswatchdb:4322" \
    NWDB_MCP_MAX_TOKENS="12000" \
    NWDB_MCP_DIGEST="1"

# CMD, not ENTRYPOINT: a compose `command:` REPLACES the default run
# (e.g. the e2e client) instead of being appended to the server's arguments,
# which would start the stdio server with junk argv and hang.
CMD ["python", "-m", "nwdb_mcp.server"]
