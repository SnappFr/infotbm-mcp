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
# This is the generic, unscoped variable, not the project-scoped
# SETUPTOOLS_SCM_PRETEND_VERSION_FOR_INFOTBM_MCP: hatch-vcs calls
# setuptools_scm.get_version() without a dist_name, so the scoped form is
# never read and silently falls back to fallback_version instead (verified
# against this uv.lock's setuptools-scm).
FROM python:3.12-slim AS builder

ARG VERSION=0.0.0
ENV SETUPTOOLS_SCM_PRETEND_VERSION=${VERSION}

# Pin uv to the base image's own interpreter. The repo's `.python-version`
# (3.13, a developer default) enters the context with `COPY . .`, and without
# these uv would download a managed 3.13 into /root/.local and rebuild the venv
# on it: that interpreter never reaches the runtime stage, leaving a venv whose
# `bin/python` symlink points at nothing. requires-python (>=3.12) is what the
# image must satisfy, not the developer pin.
# UV_COMPILE_BYTECODE: the runtime user cannot write into the venv, so
# precompile here instead of recompiling every module on every cold start.
# UV_LINK_MODE=copy: the cache mount is another filesystem, hardlinks fail.
ENV UV_PYTHON=/usr/local/bin/python3 \
    UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

# uv is pinned like any other dependency; a floating tag would defeat the
# point of pinning everything else in uv.lock.
COPY --from=ghcr.io/astral-sh/uv:0.12.19 /uv /uvx /bin/

WORKDIR /app

# Dependencies first, in their own cache-friendly layer: this re-runs only
# when uv.lock or pyproject.toml change, not on every source edit. `--frozen`
# rather than `--locked`: the lockfile is trusted as-is, matching the
# `uv run --frozen` convention everywhere else in this project (CLAUDE.md),
# so uv never has reason to touch uv.lock mid-build.
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    --mount=type=bind,source=README.md,target=README.md \
    uv sync --frozen --no-install-project --no-editable --no-dev

# Now the project itself. VERSION/SETUPTOOLS_SCM_PRETEND_VERSION must be set
# before this step, since it is where hatch-vcs actually resolves a version.
COPY . .
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-editable --no-dev

# --- Runtime stage --------------------------------------------------------
FROM python:3.12-slim

LABEL org.opencontainers.image.source="https://github.com/obeone/infotbm-mcp" \
      org.opencontainers.image.description="MCP server for Bordeaux Métropole public transport (TBM)" \
      org.opencontainers.image.licenses="MIT"

# UID/GID above 10000 avoids colliding with a real account once /data is
# bind-mounted from the host.
RUN groupadd -r -g 10001 app && useradd -r -u 10001 -g app app

WORKDIR /app
# Only the prebuilt virtual environment crosses the stage boundary, so the
# runtime image carries no source checkout, no build tools and no uv itself.
# Left owned by root on purpose: the server has no reason to rewrite its own
# code or dependencies at runtime, and a compromised process should not either.
COPY --from=builder /app/.venv /app/.venv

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
# The port follows INFOTBM_PORT (a --port flag cannot be seen from here, so
# change the port through the env var). In stdio mode there is no HTTP
# endpoint to probe, whether stdio was chosen by env var or by a
# `--transport stdio` argument (visible in PID 1's command line), so the check
# passes instead of flagging every stdio container unhealthy.
HEALTHCHECK --interval=30s --timeout=3s --start-period=15s --retries=3 \
  CMD python -c "import os, urllib.request as u; stdio = os.environ.get('INFOTBM_TRANSPORT') == 'stdio' or b'stdio' in open('/proc/1/cmdline', 'rb').read(); stdio or u.urlopen('http://127.0.0.1:%s/health' % os.environ.get('INFOTBM_PORT', '8000'), timeout=2).read()"

# ENTRYPOINT, not CMD: `docker run image --transport stdio` then appends to
# it (`infotbm-mcp --transport stdio`) instead of replacing it outright, which
# is what a CMD-only image would do, leaving `--transport` as the attempted
# command. Exec form: the shell form would make /bin/sh PID 1 and swallow
# SIGTERM, turning every `docker stop` into a 10-second wait for SIGKILL.
ENTRYPOINT ["infotbm-mcp"]
