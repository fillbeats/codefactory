"""Outbound network allow-list for Docker sandboxes (step 5; brief 02 WS-P 3).

In ``allowlist`` mode (``NetworkPolicy.mode``) a sandbox joins only the internal network ``codefactory-sandboxes``,
which has no route out. The only way out is an egress proxy container (``sandbox-image/egress-proxy/``) attached to
that network and to an outside network (the default bridge). It allows only the policy's hosts; the sandbox gets
``HTTP_PROXY``/``HTTPS_PROXY`` pointing at it. One proxy runs per distinct allow-list (named after its hash), shared by
every sandbox with that list, and kept running between tasks.

Deployment constraint: an internal network has no published ports, so the worker reaches an allowlist sandbox at
its address on ``codefactory-sandboxes`` (``http://<ip>:8000``). The worker must therefore run in a container
attached to that network. That is why ``open`` stays the default for local development (``cf run`` on a laptop).

Known limits: sandboxes on the internal network can reach each other's agent-server port (each is protected by its
own ``SESSION_API_KEY``), and every proxy on the network is reachable from every sandbox, so all allow-lists in use
are effectively shared.

An entry allows ports 80 and 443 of a public address; ``host:port`` allows that port, on a private address too. The
model proxy is listed that way: allowing its host must not open everything else that computer serves (D-45).
"""

from __future__ import annotations

import contextlib
import hashlib
import ipaddress
import re
import threading
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

import docker
import docker.errors
from docker.types import LogConfig, Ulimit

from codefactory.core import SandboxError, get_logger

log = get_logger(__name__)

SANDBOX_NETWORK = "codefactory-sandboxes"
EGRESS_IMAGE = "codefactory-egress-proxy:local"
EGRESS_NAME_PREFIX = "codefactory-egress-"
EGRESS_PORT = 3128
EGRESS_OUTSIDE_NETWORK = "bridge"
LABEL_COMPONENT = "codefactory.component"
LABEL_ALLOW_HASH = "codefactory.egress_allow"
COMPONENT_EGRESS = "egress-proxy"
COMPONENT_NETWORK = "sandbox-network"
NO_PROXY = "localhost,127.0.0.1,::1"
SANDBOX_PORT = 8000
EGRESS_VERSION = "v3"  # v2: ports, no private addresses behind a bare name; v3: names in TLS, limits per sandbox
READY_MARKER = b"egress proxy v3 on"  # what sandbox-image/egress-proxy/proxy.py logs once it listens
OLD_MARKER = b"egress proxy "  # what an image from before EGRESS_VERSION logs
WEB_PORTS = (80, 443)
EGRESS_MEMORY = "512m"  # what CONNECTIONS_MAX of the proxy needs at worst
LOG_LIMIT = {"max-size": "10m", "max-file": "2"}

_HOST_NAME = re.compile(r"^(\*\.)?([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*$")


# ------------------------------------------------------------------------------------------------ allow-list


def normalize_host(host: str) -> str:
    name = host.strip().lower().rstrip(".")
    if name.startswith("[") and name.endswith("]"):
        name = name[1:-1]
    return name


def split_entry(raw: str) -> tuple[str, int | None] | None:
    """``host``, ``host:port`` or an IP address (``[v6]:port``) of the allow-list: its name and port. None when it is
    malformed."""
    text = raw.strip()
    port: int | None = None
    if text.startswith("["):
        name, bracket, rest = text[1:].partition("]")
        if not bracket or (rest and not rest.startswith(":")):
            return None
        port_text = rest[1:] if rest else None
    elif text.count(":") == 1:
        name, port_text = text.split(":")
    else:
        name, port_text = text, None
    if port_text is not None:
        if not re.fullmatch(r"[0-9]{1,5}", port_text) or not 0 < int(port_text) < 65536:
            return None
        port = int(port_text)
    name = normalize_host(name)
    return (name, port) if _HOST_NAME.match(name) or _is_ip(name) else None


def validate_allowlist(hosts: Iterable[str]) -> tuple[str, ...]:
    """Normalised, de-duplicated and sorted entries. Each is a host name, ``*.domain`` or an IP literal, with or
    without a port."""
    entries: set[str] = set()
    for raw in hosts:
        if not raw.strip():
            continue
        found = split_entry(raw)
        if found is None:
            raise SandboxError("network_allowlist_invalid", f"Not a host name for the network allow-list: {raw!r}.")
        name, port = found
        entries.add(name if port is None else f"[{name}]:{port}" if ":" in name else f"{name}:{port}")
    return tuple(sorted(entries))


def _is_ip(text: str) -> bool:
    try:
        ipaddress.ip_address(text)
    except ValueError:
        return False
    return True


def host_allowed(host: str, allow: Iterable[str], port: int = 443) -> bool:
    """Exact match, or a subdomain of a ``*.domain`` entry (not the domain itself); on the entry's port, or a web port
    when it names none. Mirrors the egress proxy."""
    name = normalize_host(host)
    for raw in allow:
        found = split_entry(raw)
        if found is None or not name:
            continue
        entry, only = found
        named = name == entry or (entry.startswith("*.") and name.endswith(entry[1:]) and name != entry[1:])
        if named and (port == only if only is not None else port in WEB_PORTS):
            return True
    return False


def allow_hash(allow: Iterable[str]) -> str:
    """Names the proxy of a list. The version is part of it: a proxy started before an upgrade is not used on."""
    return hashlib.sha256(",".join([EGRESS_VERSION, *sorted(allow)]).encode()).hexdigest()[:12]


def proxy_env(proxy_url: str) -> dict[str, str]:
    """Environment for a sandbox behind ``proxy_url``. Both spellings: curl reads only lowercase ``http_proxy``."""
    return {
        "HTTP_PROXY": proxy_url,
        "HTTPS_PROXY": proxy_url,
        "http_proxy": proxy_url,
        "https_proxy": proxy_url,
        "NO_PROXY": NO_PROXY,
        "no_proxy": NO_PROXY,
    }


def network_url(attrs: Mapping[str, Any], network: str = SANDBOX_NETWORK) -> str | None:
    """``http://<ip>:8000`` from a container's inspect data, when it has an address on ``network``."""
    networks = (attrs.get("NetworkSettings") or {}).get("Networks") or {}
    ip = (networks.get(network) or {}).get("IPAddress")
    return f"http://{ip}:{SANDBOX_PORT}" if ip else None


# ------------------------------------------------------------------------------------------------ egress


@dataclass
class EgressManager:
    """Creates the internal network and the egress proxies on demand. Synchronous; called from worker threads.

    ``labels`` are added to everything it creates (tests use them to clean up only their own resources).
    ``extra_hosts`` lets the proxy resolve ``host.docker.internal`` on Linux, for a model proxy on the host.
    """

    image: str = EGRESS_IMAGE
    network: str = SANDBOX_NETWORK
    outside_network: str = EGRESS_OUTSIDE_NETWORK
    name_prefix: str = EGRESS_NAME_PREFIX
    labels: dict[str, str] = field(default_factory=lambda: {})
    extra_hosts: dict[str, str] = field(default_factory=lambda: {"host.docker.internal": "host-gateway"})
    ready_timeout_s: float = 15.0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def proxy_name(self, allow: Iterable[str]) -> str:
        return f"{self.name_prefix}{allow_hash(allow)}"

    def proxy_url(self, allow: Iterable[str]) -> str:
        return f"http://{self.proxy_name(allow)}:{EGRESS_PORT}"

    def network_kwargs(self) -> dict[str, Any]:
        """``networks.create`` arguments: a bridge with no route out (``internal``)."""
        return {
            "name": self.network,
            "driver": "bridge",
            "internal": True,
            "labels": {**self.labels, LABEL_COMPONENT: COMPONENT_NETWORK},
        }

    def proxy_run_kwargs(self, allow: tuple[str, ...]) -> dict[str, Any]:
        """``containers.run`` arguments for one proxy: small, unprivileged, read-only, restarted by Docker."""
        kwargs: dict[str, Any] = {
            "image": self.image,
            "name": self.proxy_name(allow),
            "detach": True,
            "network": self.outside_network,
            "environment": {"ALLOW_HOSTS": ",".join(allow), "PORT": str(EGRESS_PORT)},
            "labels": {**self.labels, LABEL_COMPONENT: COMPONENT_EGRESS, LABEL_ALLOW_HASH: allow_hash(allow)},
            "mem_limit": EGRESS_MEMORY,
            "memswap_limit": EGRESS_MEMORY,
            "nano_cpus": 500_000_000,
            "pids_limit": 64,
            "ulimits": [Ulimit(name="nofile", soft=4096, hard=4096)],
            "read_only": True,
            "security_opt": ["no-new-privileges"],
            "cap_drop": ["ALL"],
            "restart_policy": {"Name": "unless-stopped"},
            "log_config": LogConfig(type="local", config=dict(LOG_LIMIT)),
        }
        if self.extra_hosts:
            kwargs["extra_hosts"] = dict(self.extra_hosts)
        return kwargs

    def ensure(self, client: docker.DockerClient, allow: Iterable[str]) -> str:
        """The internal network and a running proxy for ``allow`` exist; returns the proxy URL sandboxes use."""
        entries = validate_allowlist(allow)
        with self._lock:
            network = self._ensure_network(client)
            self._ensure_proxy(client, network, entries)
        return self.proxy_url(entries)

    def _ensure_network(self, client: docker.DockerClient) -> Any:
        found = [n for n in client.networks.list(names=[self.network]) if n.name == self.network]
        if found:
            return found[0]
        try:
            network = client.networks.create(**self.network_kwargs())
        except docker.errors.APIError as error:
            if error.status_code != 409:  # another worker created it meanwhile
                raise
            return client.networks.get(self.network)
        log.info("sandbox_network_created", network=self.network)
        return network

    def _ensure_proxy(self, client: docker.DockerClient, network: Any, allow: tuple[str, ...]) -> None:
        name = self.proxy_name(allow)
        try:
            container = client.containers.get(name)
        except docker.errors.NotFound:
            container = None
        if container is not None:
            container.reload()
            attached = self.network in ((container.attrs.get("NetworkSettings") or {}).get("Networks") or {})
            if container.status == "running" and attached:
                return
            container.remove(force=True)
        try:
            client.images.get(self.image)
        except docker.errors.ImageNotFound as error:
            raise SandboxError(
                "image_not_found",
                f"The egress proxy image {self.image} is not on this machine. "
                "Build it: sandbox-image/egress-proxy/build.sh",
            ) from error
        try:
            container = client.containers.run(**self.proxy_run_kwargs(allow))
        except docker.errors.APIError as error:
            if error.status_code != 409:  # created by another worker meanwhile: use that one
                raise
            return
        try:
            network.connect(container, aliases=[name])
            self._wait_listening(container)
        except BaseException:
            with contextlib.suppress(docker.errors.DockerException, OSError):
                container.remove(force=True)
            raise
        log.info("egress_proxy_created", name=name, hosts=len(allow))

    def _wait_listening(self, container: Any) -> None:
        """Until the proxy logs that it listens (it prints ``READY_MARKER`` once its socket is open)."""
        deadline = time.monotonic() + self.ready_timeout_s
        while True:
            container.reload()
            if container.status not in {"created", "running"}:
                raise SandboxError("egress_proxy_failed", "The egress proxy stopped right after starting.")
            logs = container.logs(tail=20)
            if READY_MARKER in logs:
                return
            if OLD_MARKER in logs:
                raise SandboxError(
                    "egress_proxy_old",
                    f"The egress proxy image {self.image} is from an older version. "
                    "Build it again: sandbox-image/egress-proxy/build.sh",
                )
            if time.monotonic() >= deadline:
                raise SandboxError("egress_proxy_failed", "The egress proxy did not start listening in time.")
            time.sleep(0.1)

    def teardown(self, client: docker.DockerClient) -> None:
        """Remove the proxies and the network this manager's labels select. Sandboxes must be gone first."""
        selector = [f"{k}={v}" for k, v in self.labels.items()]
        proxies = client.containers.list(
            all=True, filters={"label": [*selector, f"{LABEL_COMPONENT}={COMPONENT_EGRESS}"]}
        )
        for container in proxies:
            if str(container.name or "").startswith(self.name_prefix):
                with contextlib.suppress(docker.errors.NotFound):
                    container.remove(force=True)
        for network in client.networks.list(names=[self.network]):
            if network.name != self.network:
                continue
            labels = network.attrs.get("Labels") or {}
            if labels.get(LABEL_COMPONENT) == COMPONENT_NETWORK and all(
                labels.get(k) == v for k, v in self.labels.items()
            ):
                try:
                    network.remove()
                except docker.errors.NotFound:
                    pass
                except docker.errors.APIError as error:
                    log.warning("sandbox_network_in_use", network=self.network, status=error.status_code)
