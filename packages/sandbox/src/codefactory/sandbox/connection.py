"""Finding and connecting to the Docker daemon."""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping

import docker
from docker.context import ContextAPI

from codefactory.core import SandboxError, get_logger

log = get_logger(__name__)

ClientFactory = Callable[[str | None], docker.DockerClient]
"""Build a client: ``None`` means "from the environment", otherwise a daemon URL such as ``unix:///…/docker.sock``."""


def default_client_factory(base_url: str | None) -> docker.DockerClient:
    if base_url is None:
        return docker.from_env()
    return docker.DockerClient(base_url=base_url)


def current_context_host() -> tuple[str, str] | None:
    """The active Docker context's name and daemon URL (as ``docker context ls`` shows it), or None."""
    try:
        context = ContextAPI.get_current_context()
    except Exception:  # a broken ~/.docker config only means there is no context to try
        return None
    if not context.Host:
        return None
    return str(context.name), str(context.Host)


def connect(
    *,
    environ: Mapping[str, str] | None = None,
    factory: ClientFactory = default_client_factory,
    context_host: Callable[[], tuple[str, str] | None] = current_context_host,
) -> docker.DockerClient:
    """Connect and ping. Honours ``DOCKER_HOST``; otherwise tries the default, then the active Docker context.

    Raises ``SandboxError(code="docker_unavailable")`` with a hint when nothing answers. Synchronous: call it in a
    thread.
    """
    env = os.environ if environ is None else environ
    if env.get("DOCKER_HOST"):
        candidates: list[tuple[str, str | None]] = [("DOCKER_HOST", None)]
    else:
        candidates = [("the default socket", None)]
        found = context_host()
        if found is not None:
            name, host = found
            candidates.append((f"Docker context '{name}' ({host})", host))

    tried: list[str] = []
    for label, base_url in candidates:
        client: docker.DockerClient | None = None
        try:
            client = factory(base_url)
            client.ping()
        except Exception as error:  # every failure means "try the next way"; reported below
            log.debug("docker_connect_failed", via=label, error=type(error).__name__)
            tried.append(label)
            if client is not None:
                client.close()
            continue
        return client

    if env.get("DOCKER_HOST"):
        hint = "DOCKER_HOST is set but nothing answers there. Check its value, or unset it to use Docker Desktop."
    else:
        hint = "Start Docker Desktop (or the Docker daemon), or set DOCKER_HOST to the daemon's socket."
    raise SandboxError("docker_unavailable", f"Docker is not reachable (tried {', '.join(tried)}). {hint}")
