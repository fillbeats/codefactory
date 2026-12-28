# syntax=docker/dockerfile:1.7
# The Code Factory machine image (D-44): `codefactory` on top of the sandbox image, so a user can run their tasks on
# their own computer inside a container. Tasks run in host mode inside this container (CODEFACTORY_ISOLATED=1): the
# container is the isolation; no Docker socket is needed or wanted.
#
# Build from the repository root, after deploy/build_machine_dist.sh:
#   deploy/build_machine_dist.sh dist/machine
#   docker build -f deploy/machine.Dockerfile --build-arg SANDBOX_IMAGE=codefactory-sandbox:local \
#     -t codefactory-machine:local .
# Use:
#   docker run -it --rm -v codefactory:/home/openhands/.codefactory codefactory-machine:local login
#   docker run -d --restart unless-stopped -v codefactory:/home/openhands/.codefactory codefactory-machine:local up

ARG SANDBOX_IMAGE=codefactory-sandbox:local
FROM ${SANDBOX_IMAGE}

USER root
# Third-party packages at uv.lock's versions from PyPI; Code Factory's own wheels (and the pinned beats build of
# openhands-*) only from dist/, installed without dependency resolution, so no package of those names is ever taken
# from PyPI.
RUN --mount=type=bind,source=dist/machine,target=/tmp/codefactory-dist \
    set -eu; \
    uv venv --quiet --python /usr/local/bin/python3 /opt/codefactory; \
    uv pip install --quiet --python /opt/codefactory/bin/python -r /tmp/codefactory-dist/constraints.txt; \
    uv pip install --quiet --python /opt/codefactory/bin/python --no-deps /tmp/codefactory-dist/*.whl; \
    ln -sf /opt/codefactory/bin/codefactory /usr/local/bin/codefactory; \
    /opt/codefactory/bin/codefactory --version; \
    install -d -o openhands -g openhands -m 0700 /home/openhands/.codefactory
# cf-preview that keeps each task's screenshots in its own folder (CF_PREVIEWS_DIR).
COPY sandbox-image/preview/cf-preview.mjs /usr/local/lib/codefactory-preview/cf-preview.mjs

ENV CODEFACTORY_ISOLATED=1 \
    CODEFACTORY_HOME=/home/openhands/.codefactory \
    CODEFACTORY_AGENT_SERVER=/usr/local/bin/openhands-agent-server \
    PYTHONUNBUFFERED=1
LABEL org.opencontainers.image.title="codefactory-machine" \
      org.opencontainers.image.description="Code Factory on your own computer: codefactory login, codefactory up"
WORKDIR /home/openhands
USER openhands
VOLUME ["/home/openhands/.codefactory"]
ENTRYPOINT ["tini", "--", "codefactory"]
CMD ["up"]
