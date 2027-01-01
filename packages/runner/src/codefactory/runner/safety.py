"""Settings turned into what the runner hands its ports: the sandbox it asks for and its network policy."""

from __future__ import annotations

from codefactory.contracts import AgentProfile, NetworkPolicy, SandboxSpec
from codefactory.core import Settings, get_logger, lookup_env, split_url
from codefactory.sandbox.warm_pool import DEFAULT_POOL_TTL_S

log = get_logger(__name__)

# The hosts a native CLI (D-42) talks to with the user's login: its model service and its sign-in service.
NATIVE_CLI_HOSTS: dict[str, tuple[str, ...]] = {
    "codex": ("chatgpt.com", "*.chatgpt.com", "api.openai.com", "auth.openai.com"),
    "claude": (),  # it talks to the pass-through on the user's computer (D-104), not to the internet
}


# Tools in the sandbox must never wait for a person: a prompt nobody answers holds the agent until its command
# timeout (harness eval: `npx tsc` waited 240 s at "Ok to proceed?"). npm_config_yes=false makes npx refuse to install
# a missing package instead of asking; CI=true turns off watch modes and most setup wizards.
NONINTERACTIVE_ENV: dict[str, str] = {
    "CI": "true",
    "npm_config_yes": "false",
    "npm_config_fund": "false",
    "npm_config_update_notifier": "false",
    "NEXT_TELEMETRY_DISABLED": "1",
    "GIT_TERMINAL_PROMPT": "0",
    "PIP_NO_INPUT": "1",
    "DEBIAN_FRONTEND": "noninteractive",
}


def sandbox_spec_for(
    settings: Settings, profile: AgentProfile, *, ttl_seconds: int, cache_volume: str | None = None
) -> SandboxSpec:
    """The sandbox a task with ``profile`` gets. A warm pool is made of these too: it only serves a task that asks for
    exactly what it holds."""
    return SandboxSpec(
        image=settings.sandbox_image,
        cpus=settings.sandbox_cpus,
        memory_mb=settings.sandbox_memory_mb,
        env=dict(NONINTERACTIVE_ENV),
        ttl_seconds=ttl_seconds,
        labels={"codefactory.profile": profile.name},
        network=sandbox_network_policy(settings, profile),
        cache_volume=cache_volume,
        disk_mb=settings.sandbox_disk_mb,
    )


def pool_spec(settings: Settings, profile: AgentProfile) -> SandboxSpec | None:
    """What a warm pool (``CF_WARM_POOL_SIZE``) keeps ready: the sandbox of a task with the default profile. None
    without a pool, and when GitHub tasks get their user's package cache: a sandbox cannot get a volume once it runs,
    so no task could ever use one that waits."""
    if settings.warm_pool_size == 0:
        return None
    if keeps_package_caches(settings):
        log.warning("warm_pool_off", reason="tasks get their own package cache", fix="CF_PACKAGE_CACHE=false")
        return None
    return sandbox_spec_for(settings, profile, ttl_seconds=DEFAULT_POOL_TTL_S)


def keeps_package_caches(settings: Settings) -> bool:
    """Whether GitHub tasks get their user's package cache: a volume, which only Docker sandboxes have."""
    return settings.package_cache and settings.sandbox_provider == "docker"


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
    parts = split_url(url)
    default = {"https": 443, "http": 80, "git": 9418}.get(parts.scheme)
    if not parts.hostname or default is None:
        return None
    return f"{parts.hostname}:{parts.port or default}"
