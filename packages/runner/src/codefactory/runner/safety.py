"""Step 5 settings turned into what the runner hands its ports: the sandbox's network policy."""

from __future__ import annotations

from urllib.parse import urlsplit

from codefactory.contracts import AgentProfile, NetworkPolicy
from codefactory.core import Settings

# The hosts a native CLI (D-42) talks to with the user's login: its model service and its sign-in service.
NATIVE_CLI_HOSTS: dict[str, tuple[str, ...]] = {
    "codex": ("chatgpt.com", "*.chatgpt.com", "api.openai.com", "auth.openai.com"),
}


def sandbox_network_policy(settings: Settings, profile: AgentProfile | None = None) -> NetworkPolicy:
    """``open`` (the default), or ``allowlist`` with ``network_allowlist`` plus the model proxy's host when the model
    proxy is on (the agent's model calls then leave the sandbox through the egress proxy too), or a native CLI's own
    hosts for a native profile."""
    if settings.sandbox_network == "open":
        return NetworkPolicy(mode="open")
    allow = list(settings.network_allowlist)
    if profile is not None and profile.native is not None:
        allow += [h for h in NATIVE_CLI_HOSTS[profile.native.cli] if h not in allow]
    elif settings.model_proxy:
        host = urlsplit(settings.model_proxy_url).hostname
        if host and host not in allow:
            allow.append(host)
    return NetworkPolicy(mode="allowlist", allow=allow)
