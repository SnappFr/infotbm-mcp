# syntax=docker/dockerfile:1

# --- Build stage ---------------------------------------------------------
# hatch-vcs derives the package version from the nearest `vX.Y.Z` git tag
# (see the "Versioning" section of CLAUDE.md). A container build usually has
# no such tag in reach: the build context is a tree, not a git checkout, and
# even `COPY .git .` would carry a shallow or worktree-linked `.git` that
# does not resolve tags either. `fallback_version = "0.0.0"` in
# pyproject.toml keeps `docker build .` working regardless, and
# SETUPTOOLS_SCM_PRETEND_VERSION (the mechanism hatch-vcs delegates to)
# lets a release pipeline pass the real tag in instead, e.g.:
#   docker build --build-arg VERSION=1.2.3 .
FROM python:3.12-slim AS builder

ARG VERSION
ENV SETUPTOOLS_SCM_PRETEND_VERSION=${VERSION}

# uv is pinned like any other dependency; a floating tag would defeat the
# point of pinning everything else in uv.lock.
COPY --from=ghcr.io/astral-sh/uv:0.12.19 /uv /uvx /bin/

WORKDIR /app

# Dependencies first, in their own cache-friendly layer: this re-runs only
# when uv.lock or pyproject.toml change, not on every source edit.
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    --mount=type=bind,source=README.md,target=README.md \
    uv sync --locked --no-install-project --no-editable --no-dev

# Now the project itself. VERSION/SETUPTOOLS_SCM_PRETEND_VERSION must be set
# before this step, since it is where hatch-vcs actually resolves a version.
COPY . .
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-editable --no-dev

# --- Runtime stage --------------------------------------------------------
FROM python:3.12-slim

LABEL org.opencontainers.image.source="https://github.com/obeone/infotbm-mcp" \
      org.opencontainers.image.description="MCP server for Bordeaux Métropole public transport (TBM)"

# Created before the --chown below: that flag resolves "app" against this
# stage's own /etc/passwd, and a fresh stage does not inherit the builder's
# user table. UID/GID above 10000 avoids colliding with a real account once
# /data is bind-mounted from the host.
RUN groupadd -r -g 10001 app && useradd -r -u 10001 -g app app

WORKDIR /app
# Only the prebuilt virtual environment crosses the stage boundary, so the
# runtime image carries no source checkout, no build tools and no uv itself.
COPY --from=builder --chown=app:app /app/.venv /app/.venv

# /data is the GTFS download and SQLite cache (see config._default_cache_dir);
# declaring it a volume keeps a rebuild from throwing away an already-imported
# feed. It is created and handed to `app` here because the entrypoint itself
# runs as that user and never touches the filesystem as root.
RUN mkdir /data && chown app:app /data
VOLUME /data

USER app

ENV PATH="/app/.venv/bin:$PATH" \
    INFOTBM_CACHE_DIR=/data \
    INFOTBM_TRANSPORT=http \
    INFOTBM_HOST=0.0.0.0 \
    INFOTBM_PORT=8000

EXPOSE 8000

# urllib.request.urlopen raises on a non-2xx status, so a plain call is
# already a pass/fail check; no separate status inspection needed. curl is
# not shipped in python:3.12-slim, which is why this uses the stdlib instead.
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/health', timeout=2).read()"

# Exec form: the shell form would make /bin/sh PID 1 and swallow SIGTERM,
# turning every `docker stop` into a 10-second wait for SIGKILL.
CMD ["infotbm-mcp"]
