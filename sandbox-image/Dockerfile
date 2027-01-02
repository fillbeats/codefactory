# Code Factory sandbox image: the beats/OpenHands agent-server plus the tools a coding agent commonly needs.
#
# Build it with ./build.sh, which reads the pinned versions from VERSION. The SDK in packages/agent and this image
# must come from the same version (D-3): bump them together, never one alone. See README.md.

# The base image is a build argument so that, once our fork diverges, the image can be built from the fork's own
# agent-server image instead (D-3, "Revisit when").
ARG AGENT_SERVER_VERSION=1.73.1
ARG AGENT_SERVER_IMAGE=ghcr.io/openhands/agent-server:${AGENT_SERVER_VERSION}-python
# The agent-server unpacked once, here, instead of at the start of every sandbox (launcher/openhands-agent-server.c).
# The server is started until it is up, so that everything is there, and the unpacked folder is taken.
FROM ${AGENT_SERVER_IMAGE} AS unpacked
USER root
RUN set -eu; \
    /usr/local/bin/openhands-agent-server --port 8000 >/tmp/start.log 2>&1 & \
    for _ in $(seq 1 600); do grep -q "Application startup complete" /tmp/start.log 2>/dev/null && break; sleep 1; done; \
    grep -q "Application startup complete" /tmp/start.log || { cat /tmp/start.log; exit 1; }; \
    cp -a /tmp/_MEI*/. /opt/agent-server-unpacked; \
    chmod -R a+rX,go-w /opt/agent-server-unpacked

FROM ${AGENT_SERVER_IMAGE} AS image

# Re-declared after FROM so they are visible in this stage.
ARG AGENT_SERVER_VERSION
ARG BEATS_COMMIT=unknown
ARG PNPM_VERSION=12.30.1
ARG YARN_VERSION=1.22.22
ARG PLAYWRIGHT_CORE_VERSION=1.66.1
ARG CODEX_VERSION=0.180.0
ARG CLAUDE_CODE_VERSION=2.1.358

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
# model key (nodump/nodump.c; harness eval F2). Every other process it is loaded into becomes the kernel's first choice
# when memory runs out, so that a hungry command does not take the agent-server with it (D-49).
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
    && npm cache clean --force \
    && printf '#!/bin/sh\nexec node /usr/local/lib/codefactory-preview/cf-preview.mjs "$@"\n' > /usr/local/bin/cf-preview \
    && chmod 0755 /usr/local/bin/cf-preview \
    && command -v chromium

# cf-live: the agent shares the web app it built, running, like a preview link (D-36). It starts the app in its own
# session (so it outlives the agent's terminal), records how to restart it, and forwards the live port 9000 to the
# app's port on 127.0.0.1 or ::1. The live gateway reaches 9000; state and logs go to /workspace/.cf-live.
# /opt/cf-cache: where a user's package cache volume is mounted (SandboxSpec.cache_volume). Made here, owned by the
# sandbox user, so a new volume starts out writable (Docker copies the folder's owner into an empty volume).
RUN mkdir -p /opt/cf-cache && chown openhands:openhands /opt/cf-cache
COPY live/cf-live.mjs /usr/local/lib/codefactory-live/cf-live.mjs
RUN printf '#!/bin/sh\nexec node /usr/local/lib/codefactory-live/cf-live.mjs "$@"\n' > /usr/local/bin/cf-live \
    && chmod 0755 /usr/local/bin/cf-live
EXPOSE 9000

# cf-attack: before it finishes, the agent sends the server it built what an attacker would (D-48).
COPY attack/cf-attack.mjs /usr/local/lib/codefactory-attack/cf-attack.mjs
RUN printf '#!/bin/sh\nexec node /usr/local/lib/codefactory-attack/cf-attack.mjs "$@"\n' > /usr/local/bin/cf-attack \
    && chmod 0755 /usr/local/bin/cf-attack \
    && cf-attack --help >/dev/null

# The Codex CLI, for native profiles (engine: native, D-42): Codex is then the agent, with its own tools. It is never
# signed in here: a task copies the login in for its run and removes it again (codefactory.agent.native).
RUN npm install -g --no-audit --no-fund --loglevel=error "@openai/codex@${CODEX_VERSION}" \
    && codex --version \
    && npm cache clean --force

# Claude Code, for native profiles (D-104), installed as Anthropic publishes it (its license terms apply to whoever
# ships this image). It is never signed in here: a task gets a pass to the user's computer, which holds the login.
RUN npm install -g --no-audit --no-fund --loglevel=error --allow-scripts=@anthropic-ai/claude-code \
        "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
    && claude --version \
    && npm cache clean --force

# The unpacked agent-server and the launcher that uses it.
COPY --from=unpacked /opt/agent-server-unpacked /opt/_MEI00000001agent0
COPY launcher/openhands-agent-server.c /tmp/launcher.c
RUN mkdir -p /usr/local/lib/codefactory \
    && gcc -O2 -Wall -Werror -o /usr/local/lib/codefactory/openhands-agent-server /tmp/launcher.c \
    && rm /tmp/launcher.c

# Read by `cf doctor` to compare the image with the installed SDK without starting a container.
LABEL org.opencontainers.image.title="codefactory-sandbox" \
      org.opencontainers.image.description="Code Factory sandbox: beats agent-server plus coding toolchains" \
      org.opencontainers.image.version="${AGENT_SERVER_VERSION}" \
      codefactory.agent_server_version="${AGENT_SERVER_VERSION}" \
      codefactory.beats_commit="${BEATS_COMMIT}" \
      codefactory.package_cache="1" \
      codefactory.codex_version="${CODEX_VERSION}" \
      codefactory.claude_code_version="${CLAUDE_CODE_VERSION}"

# Back to the base image's non-root user, and the base image's entrypoint with the launcher in place of the server.
USER openhands
ENTRYPOINT ["tini", "--", "/usr/local/lib/codefactory/openhands-agent-server"]

# The build fails if a new version of the server's packer no longer takes the shortcut, rather than every sandbox
# quietly being slow again. In a stage of its own: what a started server leaves behind never reaches the image.
FROM image AS checked
RUN set -eu; \
    /usr/local/lib/codefactory/openhands-agent-server --port 8000 >/tmp/start.log 2>&1 & \
    for _ in $(seq 1 600); do grep -q "Application startup complete" /tmp/start.log 2>/dev/null && break; sleep 1; done; \
    grep -q "Application startup complete" /tmp/start.log || { cat /tmp/start.log; exit 1; }; \
    if ls -d /tmp/_MEI* >/dev/null 2>&1; then echo "the agent-server unpacked itself again"; exit 1; fi; \
    touch /tmp/start-checked

FROM image
COPY --from=checked /tmp/start-checked /usr/local/lib/codefactory/start-checked
