"""Step 5 settings turned into what the runner hands its ports: the sandbox's network policy."""

from __future__ import annotations

from urllib.parse import urlsplit

from codefactory.contracts import AgentProfile, NetworkPolicy
from codefactory.core import Settings, lookup_env

# The hosts a native CLI (D-42) talks to with the user's login: its model service and its sign-in service.
NATIVE_CLI_HOSTS: dict[str, tuple[str, ...]] = {
    "codex": ("chatgpt.com", "*.chatgpt.com", "api.openai.com", "auth.openai.com"),
}


def sandbox_network_policy(settings: Settings, profile: AgentProfile | None = None) -> NetworkPolicy:
    """``open`` (the default), or ``allowlist`` with ``network_allowlist`` plus the model proxy's host when the model
    proxy is on (the agent's model calls then leave the sandbox through the egress proxy too), or a native CLI's own
    hosts for a native profile. A Git server of your own (``github_git_url``) is reachable in both modes."""
    if settings.sandbox_network == "open":
        return NetworkPolicy(
            mode="open",
            private=settings.sandbox_private_network,
            private_allow=_private_allow(settings, profile),
            block=list(settings.sandbox_block),
        )
    allow = list(settings.network_allowlist)
    if profile is not None and profile.native is not None:
        allow += [h for h in NATIVE_CLI_HOSTS[profile.native.cli] if h not in allow]
    elif settings.model_proxy:
        proxy = host_port(settings.model_proxy_url)  # that port only: the host serves more than the model proxy
        if proxy and proxy not in allow:
            allow.append(proxy)
    git_host = host_port(settings.github_git_url)
    if git_host and git_host not in (*allow, "github.com:443"):  # github.com: as the operator's list says
        allow.append(git_host)
    return NetworkPolicy(mode="allowlist", allow=allow)


def _private_allow(settings: Settings, profile: AgentProfile | None) -> list[str]:
    """The private ``host:port`` pairs a sandbox needs (D-45): where its model calls go, where it clones from, and
    what the operator added. A public endpoint in the list changes nothing: only private addresses are blocked."""
    allow = list(settings.sandbox_private_allow)
    git_host = host_port(settings.github_git_url)
    if git_host is not None and git_host not in (*allow, "github.com:443"):
        allow.append(git_host)
    endpoint: str | None = None
    if profile is not None and profile.engine == "native":
        pass  # a native CLI talks to its own public service
    elif settings.model_proxy:
        endpoint = settings.model_proxy_url
    elif profile is not None:
        endpoint = lookup_env(profile.model.base_url_env)
    target = host_port(endpoint) if endpoint else None
    if target is not None and target not in allow:
        allow.append(target)
    return allow


def host_port(url: str) -> str | None:
    """``host:port`` of a URL (the scheme's port when it names none)."""
    parts = urlsplit(url)
    default = {"https": 443, "http": 80, "git": 9418}.get(parts.scheme)
    if not parts.hostname or default is None:
        return None
    return f"{parts.hostname}:{parts.port or default}"
