# syntax=docker/dockerfile:1.7
# Code Factory API image: FastAPI on uvicorn (D-14). Installs only codefactory-api, the live gateway and their
# dependencies (contracts, core, store): no OpenHands, no Docker SDK, no git. Also runs the database migrations
# (deploy/k8s/migrations-job.yaml) and the live gateway (python -m codefactory.live; deploy/k8s/live-gateway.yaml).
#
# Build from the repository root:
#   docker build -f deploy/api.Dockerfile -t codefactory-api:local .
# The build context is filtered by deploy/api.Dockerfile.dockerignore.

ARG PYTHON_IMAGE=python:3.12-slim-trixie
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13

FROM ${UV_IMAGE} AS uv

# ---------------------------------------------------------------------------------------------------------------- build
FROM ${PYTHON_IMAGE} AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python3.12 \
    UV_PROJECT_ENVIRONMENT=/app/.venv
# The whole workspace is bind-mounted (uv needs every member's pyproject.toml); nothing of it stays in the image.
# --no-editable installs the workspace packages into the venv, so the runtime stage needs only /app/.venv.
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=.,target=/src,rw \
    cd /src && uv sync --frozen --no-dev --no-editable --package codefactory-api --package codefactory-live

# -------------------------------------------------------------------------------------------------------------- runtime
FROM ${PYTHON_IMAGE}
# The base image is rebuilt less often than its packages are fixed.
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 10001 codefactory \
    && useradd --system --uid 10001 --gid 10001 --home-dir /home/codefactory --create-home codefactory \
    && mkdir -p /data/runs \
    && chown 10001:10001 /data/runs
# Root-owned and read-only for the service user.
COPY --from=build /app/.venv /app/.venv
# What the plugin page offers (names, labels, limits): the same files the worker runs tasks with (D-83).
COPY profiles/ /app/profiles/
ENV PATH=/app/.venv/bin:${PATH} \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    CF_LOG_FORMAT=json \
    CF_PROFILES_DIR=/app/profiles
# Configuration comes from the environment only (D-12): the working directory holds no .env and no profiles.
WORKDIR /home/codefactory
USER 10001:10001
EXPOSE 8080
# Inside the container: every interface (the port is only published where compose/k8s says), port 8080.
CMD ["python", "-m", "codefactory.api", "--host", "0.0.0.0", "--port", "8080"]
