# Code Factory sandbox image: the beats/OpenHands agent-server plus the tools a coding agent commonly needs.
#
# Build it with ./build.sh, which reads the pinned versions from VERSION. The SDK in packages/agent and this image
# must come from the same version (D-3): bump them together, never one alone. See README.md.

# The base image is a build argument so that, once our fork diverges, the image can be built from the fork's own
# agent-server image instead (D-3, "Revisit when").
ARG AGENT_SERVER_VERSION=1.73.1
ARG AGENT_SERVER_IMAGE=ghcr.io/openhands/agent-server:${AGENT_SERVER_VERSION}-python
FROM ${AGENT_SERVER_IMAGE}

# Re-declared after FROM so they are visible in this stage.
ARG AGENT_SERVER_VERSION
ARG BEATS_COMMIT=unknown
ARG PNPM_VERSION=12.30.1
ARG YARN_VERSION=1.22.22
ARG PLAYWRIGHT_CORE_VERSION=1.66.1

USER root

# Only what the agent commonly needs and the base lacks. The base already has Python, Node, npm, corepack, git,
# tini, jq, curl, make and gcc; jq and curl are listed anyway so the image does not depend on that staying true.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        build-essential \
        curl \
        jq \
        ripgrep \
        unzip \
    && rm -rf /var/lib/apt/lists/*

# pnpm and yarn through corepack, downloaded now so a task does not need the network just to run them. The corepack
# home is owned by the sandbox user so a repository that pins another version (packageManager field) can still fetch
# it at run time.
ENV COREPACK_HOME=/opt/corepack \
    COREPACK_ENABLE_DOWNLOAD_PROMPT=0
RUN corepack enable pnpm yarn \
    && corepack install --global "pnpm@${PNPM_VERSION}" "yarn@${YARN_VERSION}" \
    && pnpm --version \
    && yarn --version \
    && chown -R openhands:openhands "${COREPACK_HOME}"

# Git defaults for the baseline commit the orchestrator makes inside the sandbox (brief §4.3, D-5).
RUN git config --system user.name "Code Factory" \
    && git config --system user.email "codefactory@localhost" \
    && git config --system init.defaultBranch main \
    && git config --system --add safe.directory /workspace/project

# The agent-server runs non-dumpable, so the agent's commands (same user) cannot read its memory, where it holds the
# model key (nodump/nodump.c; harness eval F2). The library acts only in the agent-server process.
COPY nodump/nodump.c /tmp/nodump.c
RUN gcc -O2 -shared -fPIC -o /usr/local/lib/codefactory-nodump.so /tmp/nodump.c \
    && rm /tmp/nodump.c \
    && chmod 0755 /usr/local/lib/codefactory-nodump.so
ENV LD_PRELOAD=/usr/local/lib/codefactory-nodump.so

# cf-preview: screenshots of a web page (desktop and mobile) plus overflow, console and request problems, so the agent
# can look at the UI it builds and the user can see it with the task. playwright-core drives the base image's
# Chromium; WebGL renders in software. Screenshots go to /workspace/.cf-previews, outside the repository.
COPY preview/cf-preview.mjs /usr/local/lib/codefactory-preview/cf-preview.mjs
RUN cd /usr/local/lib/codefactory-preview \
    && npm init -y >/dev/null \
    && npm install --no-audit --no-fund --loglevel=error "playwright-core@${PLAYWRIGHT_CORE_VERSION}" \
    && printf '#!/bin/sh\nexec node /usr/local/lib/codefactory-preview/cf-preview.mjs "$@"\n' > /usr/local/bin/cf-preview \
    && chmod 0755 /usr/local/bin/cf-preview \
    && command -v chromium

# Read by `cf doctor` to compare the image with the installed SDK without starting a container.
LABEL org.opencontainers.image.title="codefactory-sandbox" \
      org.opencontainers.image.description="Code Factory sandbox: beats agent-server plus coding toolchains" \
      org.opencontainers.image.version="${AGENT_SERVER_VERSION}" \
      codefactory.agent_server_version="${AGENT_SERVER_VERSION}" \
      codefactory.beats_commit="${BEATS_COMMIT}"

# Back to the base image's non-root user. The entrypoint (tini + agent-server) is inherited unchanged.
USER openhands
