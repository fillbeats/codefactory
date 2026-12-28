# syntax=docker/dockerfile:1.7
# The Code Factory machine image (D-44): `codefactory` on top of the sandbox image, so a user can run their tasks on
# their own computer inside a container. Tasks run in host mode inside this container: the container is the
# isolation from the user's computer, and no Docker socket is needed or wanted.
#
# Inside it, two users (D-44, review R3):
# - `codefactory` itself runs as root, its machine key in /var/lib/codefactory (0700, root only);
# - each task's agent-server runs as `openhands` (uid 10001), without sudo, in a folder of its own under
#   /home/openhands/work. The agent can read neither the key nor codefactory's memory or environment, so a
#   prompt-injected repository cannot take over the machine.
#
# Build from the repository root, after deploy/build_machine_dist.sh:
#   deploy/build_machine_dist.sh dist/machine
#   docker build -f deploy/machine.Dockerfile --build-arg SANDBOX_IMAGE=codefactory-sandbox:local \
#     -t codefactory-machine:local .
# Use:
#   docker run -it --rm -v codefactory:/var/lib/codefactory codefactory-machine:local login
#   docker run -d --restart unless-stopped --cap-add NET_ADMIN -v codefactory:/var/lib/codefactory codefactory-machine:local up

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
    /opt/codefactory/bin/codefactory --version
# The agent user loses every way to root the sandbox image gives it: here the container holds a long-lived secret.
# Its sudo rule (in /etc/sudoers itself) and group go, and no program keeps a setuid bit (sudo, su, mount…). The
# last lines prove it: the build fails if the agent user can still become root.
RUN set -eu; \
    sed -i '/^openhands[[:space:]]/d' /etc/sudoers; \
    rm -f /etc/sudoers.d/*; \
    gpasswd -d openhands sudo >/dev/null 2>&1 || true; \
    find / -xdev -perm /6000 -type f -exec chmod ug-s {} + 2>/dev/null; \
    if [ -n "$(find / -xdev -perm /6000 -type f 2>/dev/null)" ]; then echo "setuid programs left" >&2; exit 1; fi; \
    if setpriv --reuid=10001 --regid=10001 --clear-groups sudo -n true 2>/dev/null; then \
        echo "the agent user can still use sudo" >&2; exit 1; \
    fi; \
    install -d -o root -g root -m 0700 /var/lib/codefactory; \
    install -d -o openhands -g openhands -m 0700 /home/openhands/work
# cf-preview that keeps each task's screenshots in its own folder (CF_PREVIEWS_DIR).
COPY sandbox-image/preview/cf-preview.mjs /usr/local/lib/codefactory-preview/cf-preview.mjs

ENV CODEFACTORY_ISOLATED=1 \
    CODEFACTORY_HOME=/var/lib/codefactory \
    CODEFACTORY_AGENT_USER=openhands \
    CODEFACTORY_WORK_DIR=/home/openhands/work \
    CODEFACTORY_AGENT_SERVER=/usr/local/bin/openhands-agent-server \
    PYTHONUNBUFFERED=1
LABEL org.opencontainers.image.title="codefactory-machine" \
      org.opencontainers.image.description="Code Factory on your own computer: codefactory login, codefactory up"
WORKDIR /var/lib/codefactory
VOLUME ["/var/lib/codefactory"]
ENTRYPOINT ["tini", "--", "codefactory"]
CMD ["up"]
