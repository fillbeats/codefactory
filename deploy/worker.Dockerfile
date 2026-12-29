# syntax=docker/dockerfile:1.7
# Code Factory worker image: claims jobs, drives sandboxes (Docker or Kubernetes), pushes bundles (D-15), and serves
# the per-task model proxy on 8790 (D-16). The same image runs the machine gateway (D-44) on 8782 with
# `python -m codefactory.worker.machines`, and carries the wheels its installer serves (/app/machine-dist).
# Includes git (push from a temporary bare repository) and the agent profiles. The OpenHands SDK comes from the
# pinned beats commit (D-3), fetched with git at build time.
#
# Build from the repository root:
#   docker build -f deploy/worker.Dockerfile -t codefactory-worker:local .
# If github.com/fillbeats/beats is private, pass a read-only token as a build secret (never a build argument):
#   docker build --secret id=github_token,env=GITHUB_TOKEN -f deploy/worker.Dockerfile -t codefactory-worker:local .

ARG PYTHON_IMAGE=python:3.12-slim-trixie
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13

FROM ${UV_IMAGE} AS uv

# ---------------------------------------------------------------------------------------------------------------- build
FROM ${PYTHON_IMAGE} AS build
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python3.12 \
    UV_PROJECT_ENVIRONMENT=/app/.venv
# The token, when given, reaches git only through GIT_CONFIG_* variables of this one RUN: it is not written to any
# file or layer.
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=.,target=/src,rw \
    --mount=type=secret,id=github_token,required=false \
    set -eu; \
    if [ -s /run/secrets/github_token ]; then \
        export GIT_CONFIG_COUNT=1 \
               GIT_CONFIG_KEY_0="http.https://github.com/.extraheader" \
               GIT_CONFIG_VALUE_0="Authorization: Basic $(printf 'x-access-token:%s' "$(cat /run/secrets/github_token)" | base64 -w0)"; \
    fi; \
    cd /src && uv sync --frozen --no-dev --no-editable --package codefactory-worker; \
    # What `curl <machine gateway>/install.sh | sh` installs (D-44), served by the machine gateway from this image.
    sh /src/deploy/build_machine_dist.sh /app/machine-dist

# -------------------------------------------------------------------------------------------------------------- runtime
FROM ${PYTHON_IMAGE}
# The base image is rebuilt less often than its packages are fixed.
RUN apt-get update \
    && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 10001 codefactory \
    && useradd --system --uid 10001 --gid 10001 --home-dir /home/codefactory --create-home codefactory \
    && mkdir -p /data/runs \
    && chown 10001:10001 /data/runs
COPY --from=build /app/.venv /app/.venv
COPY --from=build /app/machine-dist /app/machine-dist
COPY profiles/ /app/profiles/
ENV PATH=/app/.venv/bin:${PATH} \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    CF_LOG_FORMAT=json \
    CF_PROFILES_DIR=/app/profiles \
    CF_ARTIFACTS_DIR=/data/runs \
    CF_MACHINE_DIST_DIR=/app/machine-dist
WORKDIR /home/codefactory
USER 10001:10001
EXPOSE 8790 8782
CMD ["python", "-m", "codefactory.worker"]
