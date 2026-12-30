"""Pick the sandbox provider from settings (step 6): Docker or Kubernetes, optionally behind a warm pool.

For the composition root (worker, CLI). A ``WarmPoolProvider`` must be started and closed by its owner
(``async with provider:`` or ``await provider.start()`` / ``await provider.close()``); a plain provider needs neither.
"""

from __future__ import annotations

from codefactory.contracts import SandboxSpec
from codefactory.core import Settings
from codefactory.sandbox.base import SandboxProvider
from codefactory.sandbox.warm_pool import WarmPoolProvider


def sandbox_provider_from_settings(
    settings: Settings, *, extra_hosts: dict[str, str] | None = None, pool: SandboxSpec | None = None
) -> SandboxProvider:
    """``CF_SANDBOX_PROVIDER`` (docker or kubernetes), in a ``WarmPoolProvider`` when ``CF_WARM_POOL_SIZE`` > 0 and
    ``pool`` says what the waiting sandboxes are: exactly what the runner asks for, or no task ever gets one.

    ``extra_hosts`` applies to Docker only (e.g. ``host.docker.internal`` for the model proxy on Linux)."""
    provider: SandboxProvider
    if settings.sandbox_provider == "kubernetes":
        from codefactory.sandbox.kubernetes import KubernetesSandboxProvider

        provider = KubernetesSandboxProvider.from_settings(settings)
    else:
        from codefactory.sandbox.docker_provider import DockerSandboxProvider

        provider = DockerSandboxProvider(extra_hosts=extra_hosts)
    if settings.warm_pool_size > 0 and pool is not None:
        return WarmPoolProvider(provider, settings.warm_pool_size, spec=pool)
    return provider
