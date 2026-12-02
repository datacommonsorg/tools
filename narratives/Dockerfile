# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# Multi-stage build for the Narratives application image: compiling the React
# SPA in Stage 1, installing Python dependencies in Stage 2, and packaging only
# the runtime artifacts onto an Alpine base in Stage 3.
#
# Build from the `narratives/` directory:
#   docker buildx build --platform linux/amd64 .
# The UI compiles with relative asset paths (`./`), so the same image serves at
# `/` or under any runtime `BASE_PATH` subpath (for example, `/labs/discover`).

# Force linux/amd64 architecture so images built on Apple Silicon run on Cloud
# Run and GKE amd64 node pools.
# hadolint ignore=DL3029
FROM --platform=linux/amd64 node:24.22.1-slim AS ui-builder

WORKDIR /build

RUN corepack enable

COPY .npmrc package.json pnpm-lock.yaml pnpm-workspace.yaml ./
COPY ui/package.json ./ui/
RUN pnpm install --frozen-lockfile

COPY ui/ ./ui/
RUN pnpm -C ui build

# Shared Alpine Python base for both the dependency builder and runtime stages
# so the virtualenv ABI and interpreter version cannot drift. Force linux/amd64
# — Cloud Run rejects arm64 silently with a "failed to find supported
# architecture" startup error.
# hadolint ignore=DL3029
FROM --platform=linux/amd64 python:3.14.10-alpine3.24 AS python-base

# Install Python dependencies in a dedicated builder stage so `uv` does not
# ship in the runtime image.
FROM python-base AS agent-builder

# uv resolves and installs from uv.lock, so the image gets exactly the versions
# committed to the repository. Pinned to a uv release rather than :latest, so
# rebuilding an old commit still uses the uv that produced its lockfile.
COPY --from=ghcr.io/astral-sh/uv:0.10.2 /uv /usr/local/bin/uv

ENV UV_LINK_MODE=copy \
    UV_NO_CACHE=1 \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /app

# Dependencies first, without the project itself, so editing application code
# does not invalidate this layer. `--no-build` fails fast if a future
# dependency update lacks a prebuilt musllinux wheel (this stage carries no C
# or Rust toolchain).
COPY agent/pyproject.toml agent/uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project --no-build

COPY agent/src/ ./src/
RUN uv sync --frozen --no-dev --no-editable

FROM python-base AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    AGENT_ROOT=/app \
    PATH="/app/.venv/bin:$PATH" \
    AGENT_PORT=5001 \
    MCP_PORT=8082 \
    TIMEZONE=UTC

WORKDIR /app

# Upgrade Alpine-managed packages on uncached builds (such as Cloud Build) to
# pick up security fixes released after the base snapshot (for example,
# libssl3 and zlib). Bundled C libraries in CPython or wheels (such as
# libexpat, cryptography's OpenSSL, and grpcio's BoringSSL) are updated via
# base image and uv.lock bumps instead.
# System deps: tzdata is needed for ZoneInfo on minimal images, and
# ca-certificates for HTTPS. Package versions are left unpinned because Alpine
# repositories drop superseded revisions across security updates.
# hadolint ignore=DL3018
RUN apk upgrade --no-cache \
    && apk add --no-cache tzdata ca-certificates

# Run the application as a non-root user while keeping `/app` owned by root.
# UID/GID 10001 matches the GKE Helm deployment's containerSecurityContext.
RUN addgroup -g 10001 appuser \
    && adduser -D -u 10001 -G appuser -s /sbin/nologin appuser

# Copy the pre-built virtualenv from Stage 2, the compiled SPA from Stage 1
# (`static/`), and fallback configuration (`defaults/`).
COPY --from=agent-builder /app/.venv ./.venv
COPY --from=ui-builder /build/ui/dist ./static/
COPY defaults/ ./defaults/

# Optional commit SHA surfaced in turn debug reports; placed after the
# dependency and asset layers so changing BUILD_SHA keeps them cached.
ARG BUILD_SHA=""
ENV BUILD_SHA=${BUILD_SHA}

USER appuser

# 8080 when this container is the Cloud Run ingress (the split deployment);
# AGENT_PORT still applies when it runs as a sidecar behind nginx.
EXPOSE 8080

# Served by Uvicorn in a single process: on 1 vCPU extra worker processes only
# contend. Scale out with Cloud Run instances, not in with workers.
#
# --timeout-graceful-shutdown 120: on SIGTERM, Uvicorn stops accepting
# connections and waits up to 120 s for in-flight requests, such as a chat
# stream, to finish before it closes them. On Cloud Run the drain is bounded
# at about 10 s instead, because Cloud Run sends SIGKILL 10 s after SIGTERM.
#
# Shell form is required here (rather than the JSON array exec form enforced by
# hadolint DL3025) so ${PORT} and ${AGENT_PORT} expand at startup: Cloud Run
# injects PORT when the container is the ingress, and falls back to AGENT_PORT
# when it runs as a sidecar behind nginx. `exec` keeps Uvicorn as PID 1 so it
# receives SIGTERM.
# hadolint ignore=DL3025
CMD exec uvicorn narratives_agent.server.app:app \
      --host 0.0.0.0 \
      --port "${PORT:-${AGENT_PORT:-5001}}" \
      --timeout-graceful-shutdown 120
