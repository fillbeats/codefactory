# syntax=docker/dockerfile:1.7
# The Code Factory machine image (D-44): `codefactory` on top of the sandbox image, so a user can run their tasks on
# their own computer inside a container. Tasks run in host mode inside this container: the container is the
# isolation from the user's computer, and no Docker socket is needed or wanted.
#
# Inside it (D-44, D-45):
# - `codefactory` runs as root, its machine key in /var/lib/codefactory (0700, root only);
# - each running task has a user of its own (cf-agent-1 to cf-agent-8), without any way to root: its home, temporary
#   files and work are closed to the other tasks, and all its processes are ended before the user is used again;
# - root owns everything tasks share (the agent-server, the package managers, the folders around their work);
# - tasks reach the internet, not the user's computer or its network. Setting that up needs --cap-add NET_ADMIN,
#   which only root can use.
# So a repository that takes over its own task can neither take over the machine nor the next task.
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
# Tasks get no way to root: the container holds a long-lived secret. The sandbox image's sudo rule (in /etc/sudoers
# itself) and group go, no program keeps a setuid bit (sudo, su, mount…), and nothing tasks share stays writable for
# them. The last lines prove it: the build fails otherwise.
RUN set -eu; \
    sed -i '/^openhands[[:space:]]/d' /etc/sudoers; \
    rm -f /etc/sudoers.d/*; \
    gpasswd -d openhands sudo >/dev/null 2>&1 || true; \
    find / -xdev -perm /6000 -type f -exec chmod ug-s {} + 2>/dev/null; \
    for n in 1 2 3 4 5 6 7 8; do \
        useradd --uid "$((10100 + n))" --no-create-home --home-dir /nonexistent --shell /bin/bash "cf-agent-$n"; \
    done; \
    find / -xdev -user openhands -exec chown -h root:root {} +; \
    rm -rf /tmp/* /var/tmp/* /opt/codefactory/.lock; \
    install -d -o root -g root -m 0700 /var/lib/codefactory; \
    install -d -o root -g root -m 0711 /work; \
    if [ -n "$(find / -xdev -perm /6000 -type f 2>/dev/null)" ]; then echo "setuid programs left" >&2; exit 1; fi; \
    if setpriv --reuid=10101 --regid=10101 --clear-groups sudo -n true 2>/dev/null; then \
        echo "a task can use sudo" >&2; exit 1; \
    fi; \
    writable="$(setpriv --reuid=10101 --regid=10101 --clear-groups find / -xdev -writable \
        ! -type l ! -path '/proc/*' ! -path '/dev/*' ! -path /tmp ! -path /var/tmp ! -path /run/lock 2>/dev/null || true)"; \
    if [ -n "$writable" ]; then echo "a task can write to: $writable" >&2; exit 1; fi
# cf-preview that keeps each task's screenshots in its own folder (CF_PREVIEWS_DIR).
COPY sandbox-image/preview/cf-preview.mjs /usr/local/lib/codefactory-preview/cf-preview.mjs

ENV CODEFACTORY_ISOLATED=1 \
    CODEFACTORY_HOME=/var/lib/codefactory \
    CODEFACTORY_AGENT_USERS=cf-agent-1,cf-agent-2,cf-agent-3,cf-agent-4,cf-agent-5,cf-agent-6,cf-agent-7,cf-agent-8 \
    CODEFACTORY_WORK_DIR=/work \
    CODEFACTORY_AGENT_SERVER=/usr/local/lib/codefactory/openhands-agent-server \
    PYTHONUNBUFFERED=1
LABEL org.opencontainers.image.title="codefactory-machine" \
      org.opencontainers.image.description="Code Factory on your own computer: codefactory login, codefactory up"
WORKDIR /var/lib/codefactory
VOLUME ["/var/lib/codefactory"]
ENTRYPOINT ["tini", "--", "codefactory"]
CMD ["up"]
