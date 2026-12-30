"""Where the proxy forwards to: the profile's real model endpoint and key, read on the worker host only."""

from __future__ import annotations

from dataclasses import dataclass

from pydantic import SecretStr

from codefactory.contracts import ModelRef
from codefactory.core import ConfigError, host_side_url, lookup_env, lookup_secret


@dataclass(frozen=True, slots=True)
class Upstream:
    """An OpenAI-compatible endpoint. ``base_url`` may or may not end in ``/v1``; ``v1_url`` normalises it."""

    base_url: str
    api_key: SecretStr

    def v1_url(self, path: str) -> str:
        """``<base>/v1/<path>``. ``path`` is relative to ``/v1``, e.g. ``chat/completions``."""
        base = self.base_url.rstrip("/")
        if not base.endswith("/v1"):
            base = f"{base}/v1"
        return f"{base}/{path.lstrip('/')}"


def upstream_with_key(model: ModelRef, api_key: SecretStr) -> Upstream:
    """The profile's endpoint with a user's own key (D-101). The address is the server's: users do not choose it."""
    base_url = lookup_env(model.base_url_env)
    if not base_url:
        raise ConfigError("model_not_configured", f"The model proxy needs {model.base_url_env} to be set.")
    return Upstream(base_url=host_side_url(base_url), api_key=api_key)


def upstream_from_env(model: ModelRef) -> Upstream:
    """The endpoint named by the profile (``ModelRef.base_url_env`` / ``api_key_env``, always ``CF_*``, D-12)."""
    base_url = lookup_env(model.base_url_env)
    api_key = lookup_secret(model.api_key_env)
    if not base_url or api_key is None:
        raise ConfigError(
            "model_not_configured",
            f"The model proxy needs {model.base_url_env} and {model.api_key_env} to be set.",
        )
    # The proxy runs on the host: a profile URL written for sandboxes (host.docker.internal) is reached on loopback.
    return Upstream(base_url=host_side_url(base_url), api_key=api_key)
