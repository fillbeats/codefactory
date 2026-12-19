"""Step 5 settings turned into what the runner hands its ports: the sandbox's network policy."""

from __future__ import annotations

from urllib.parse import urlsplit

from codefactory.contracts import NetworkPolicy
from codefactory.core import Settings


def sandbox_network_policy(settings: Settings) -> NetworkPolicy:
    """``open`` (the default), or ``allowlist`` with ``network_allowlist`` plus the model proxy's host when the model
    proxy is on (the agent's model calls then leave the sandbox through the egress proxy too)."""
    if settings.sandbox_network == "open":
        return NetworkPolicy(mode="open")
    allow = list(settings.network_allowlist)
    if settings.model_proxy:
        host = urlsplit(settings.model_proxy_url).hostname
        if host and host not in allow:
            allow.append(host)
    return NetworkPolicy(mode="allowlist", allow=allow)
