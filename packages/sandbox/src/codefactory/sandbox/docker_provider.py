"""``DockerSandboxProvider``: one container per task on the local Docker daemon (brief §4.2, D-6).

The Docker SDK is synchronous, so every call runs in a worker thread (D-7). The client connects on first use, so
building the provider never fails; an unreachable daemon surfaces as ``SandboxError(code="docker_unavailable")`` from
the first call that needs it.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import secrets
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import docker
import docker.errors
from docker.models.containers import Container
from docker.types import LogConfig, Ulimit
from pydantic import SecretStr

from codefactory.contracts import SandboxHandle, SandboxSpec
from codefactory.core import Clock, SandboxError, SystemClock, get_logger, redact_text
from codefactory.sandbox.base import (
    LABEL_CREATED_AT,
    LABEL_EXPIRES_AT,
    LABEL_MANAGED,
    LABEL_OWNER,
    LABEL_TASK_ID,
    DiskUse,
    SandboxInfo,
    StoppedBy,
)
from codefactory.sandbox.connection import connect
from codefactory.sandbox.firewall import firewall_args, own_addresses
from codefactory.sandbox.network import (
    LABEL_COMPONENT,
    LOG_LIMIT,
    SANDBOX_NETWORK,
    EgressManager,
    network_url,
    proxy_env,
)

log = get_logger(__name__)

PROVIDER_NAME = "docker"
AGENT_SERVER_PORT = "8000/tcp"
# cf-live's forwarder in the sandbox (1.9.0): the web app the agent shares, reached by the live gateway.
LIVE_PORT = "9000/tcp"
# A user's package downloads, kept between their sandboxes (SandboxSpec.cache_volume): the image makes /opt/cf-cache,
# owned by the sandbox user, so a new volume starts out writable. The package managers are pointed at it.
CACHE_MOUNT = "/opt/cf-cache"
CACHE_ENV = {
    "npm_config_cache": f"{CACHE_MOUNT}/npm",
    # pnpm 12 reads only its own prefix (npm_config_store_dir was ignored by pnpm and made npm warn on every run).
    "pnpm_config_store_dir": f"{CACHE_MOUNT}/pnpm",
    "YARN_CACHE_FOLDER": f"{CACHE_MOUNT}/yarn",
    "PIP_CACHE_DIR": f"{CACHE_MOUNT}/pip",
}
LABEL_COMPONENT_CACHE = "package-cache"
# Set by an image that makes /opt/cf-cache for the sandbox user. An older image would get a root-owned mount that npm
# cannot write to (every install would fail), so it gets no cache at all.
IMAGE_LABEL_PACKAGE_CACHE = "codefactory.package_cache"
BIND_HOST = "127.0.0.1"
NOFILE_LIMIT = 65536
MIB = 1024 * 1024
# What a sandbox prints is kept by Docker on the host's disk, without a limit unless one is set. Its processes run as
# the agent-server's user and can write there (/proc/1/fd/1), so the last 20 MB are kept, whatever the daemon's default.
CACHE_MEASURE_S = 60
CACHE_SLOW_MAX = 3
CACHE_FULL = 2**62
"""What a cache counts as when it took longer than ``CACHE_MEASURE_S`` that many times in a row: a sandbox could switch
its disk limit off with millions of tiny files."""
CACHE_MAX_AGE = timedelta(days=30)
"""A package cache is made anew after this long: caches of repositories nobody works on any more do not pile up, and
nothing a task left in one stays for good."""
HELPER_MAX_AGE = timedelta(minutes=10)
"""A container that helps for seconds and is still there after this was left by a process that was killed. It has an
expiry like a sandbox, so whoever removes those removes it; until then no cache it looks at can be dropped."""
READY_LOG_LINES = 50
PROBE_TIMEOUT_S = 2.0
PORT_POLL_S = 0.1
READY_FIRST_POLL_S = 0.1
# Every task waits for its sandbox: a ready one is not left lying. Backing off to 2 s did, for up to that long.
READY_POLL_S = 0.25
FIREWALL_WAIT_S = 60
# How long Docker may take to show a started container's published port. A deadline, not a count of attempts: on a
# busy Docker Desktop one inspect took 3 s (harness run 2026-12-24, P4).
PORT_WAIT_S = 20.0
SIGKILLED = 137  # a container's exit code: the kernel's memory killer, or ``docker kill``
OOM_NOTED_AFTER_S = 1.0


class _PortNotPublished(Exception):
    """The container runs, but Docker shows no published port (or network address) for it in time."""


DEFAULT_ENV: dict[str, str] = {
    # The base image starts a VS Code server Code Factory never uses: about 70 MB and 30 processes per sandbox.
    "OH_ENABLE_VSCODE": "false",
}

Probe = Callable[[str], int | None]
"""GET a URL and return the HTTP status, or None when nothing answers. Synchronous; runs in a thread."""


def http_status(url: str) -> int | None:
    """The default ``Probe``: a plain GET with a short timeout. Only used on the sandbox's 127.0.0.1 URL."""
    try:
        with urllib.request.urlopen(url, timeout=PROBE_TIMEOUT_S) as response:  # noqa: S310 - http://127.0.0.1 only
            return int(response.status)
    except urllib.error.HTTPError as error:
        return int(error.code)
    except (OSError, ValueError):
        return None


def build_labels(
    spec: SandboxSpec, *, owner: str, task_id: str, created_at: datetime, expires_at: datetime
) -> dict[str, str]:
    """The spec's labels plus ours. Ours win, so a spec cannot hide a sandbox from the reaper."""
    return {
        **spec.labels,
        LABEL_MANAGED: "true",
        LABEL_OWNER: owner,
        LABEL_TASK_ID: task_id,
        LABEL_CREATED_AT: created_at.isoformat(),
        LABEL_EXPIRES_AT: expires_at.isoformat(),
    }


# Variables through which an agent-server takes session keys; a spec may not set any of them.
_SESSION_KEY_VARS = ("SESSION_API_KEY", "OH_SESSION_API_KEYS_", "OH_SESSION_API_KEY_HASHES_")


def session_key_hash(session_key: str) -> str:
    """The agent-server's ``OH_SESSION_API_KEY_HASHES_0`` value for a session key."""
    return "sha256:" + hashlib.sha256(session_key.encode()).hexdigest()


def build_run_kwargs(
    spec: SandboxSpec,
    *,
    labels: Mapping[str, str],
    session_key: str,
    name: str,
    extra_hosts: Mapping[str, str] | None = None,
    proxy_url: str | None = None,
    network: str = SANDBOX_NETWORK,
) -> dict[str, Any]:
    """Arguments for ``containers.run``: resource limits and hardening from brief §4.2.

    Only the session key's SHA-256 goes into the sandbox (``OH_SESSION_API_KEY_HASHES_0``): the agent-server checks
    requests against it, so neither its environment nor its memory holds the key itself (harness eval F2).
    ``SandboxSpec.env`` may override the defaults but never set a session key variable. ``extra_hosts`` is added
    only when given (see ``DockerSandboxProvider``).

    In ``allowlist`` network mode (step 5, ``codefactory.sandbox.network``) the container joins only the internal
    ``network``, publishes no port (an internal network cannot) and gets the egress proxy at ``proxy_url`` in its
    environment, which ``SandboxSpec.env`` cannot override.
    """
    allowlist = spec.network.mode == "allowlist"
    if allowlist and not proxy_url:
        raise SandboxError("egress_proxy_missing", "An allowlist sandbox needs the egress proxy's URL.")
    memory = f"{spec.memory_mb}m"
    kwargs: dict[str, Any] = {
        "image": spec.image,
        "name": name,
        "detach": True,
        "auto_remove": True,
        "environment": {
            **DEFAULT_ENV,
            **(CACHE_ENV if spec.cache_volume else {}),
            **{k: v for k, v in spec.env.items() if not k.startswith(_SESSION_KEY_VARS)},
            **(proxy_env(proxy_url) if allowlist and proxy_url else {}),
            "OH_SESSION_API_KEY_HASHES_0": session_key_hash(session_key),
        },
        "labels": dict(labels),
        "nano_cpus": int(spec.cpus * 1_000_000_000),
        "mem_limit": memory,
        "memswap_limit": memory,  # equal to mem_limit: no swap
        "pids_limit": spec.pids_limit,
        # fsize: no single file over the disk limit, at once. The rest is measured (disk_used, D-46).
        "ulimits": [
            Ulimit(name="nofile", soft=NOFILE_LIMIT, hard=NOFILE_LIMIT),
            Ulimit(name="fsize", soft=spec.disk_mb * MIB, hard=spec.disk_mb * MIB),
        ],
        "log_config": LogConfig(type="local", config=dict(LOG_LIMIT)),
        "security_opt": ["no-new-privileges"],
        "cap_drop": ["ALL"],
        # Port 0: Docker picks a free port, which is read back afterwards (no race with other processes).
        "ports": {AGENT_SERVER_PORT: (BIND_HOST, 0), LIVE_PORT: (BIND_HOST, 0)},
    }
    if spec.cache_volume:
        kwargs["volumes"] = {spec.cache_volume: {"bind": CACHE_MOUNT, "mode": "rw"}}
    if allowlist:
        del kwargs["ports"]
        kwargs["network"] = network
    elif extra_hosts:
        kwargs["extra_hosts"] = dict(extra_hosts)
    return kwargs


def without_package_cache(kwargs: dict[str, Any]) -> dict[str, Any]:
    """The run arguments without the package cache (its mount and the package managers' variables)."""
    out = {k: v for k, v in kwargs.items() if k != "volumes"}
    out["environment"] = {k: v for k, v in kwargs["environment"].items() if k not in CACHE_ENV}
    return out


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def published_url(attrs: Mapping[str, Any], port: str = AGENT_SERVER_PORT) -> str | None:
    """``http://127.0.0.1:<port>`` from a container's inspect data, when ``port`` is published on 127.0.0.1."""
    ports = (attrs.get("NetworkSettings") or {}).get("Ports") or {}
    for binding in ports.get(port) or []:
        if binding.get("HostIp") == BIND_HOST and binding.get("HostPort"):
            return f"http://{BIND_HOST}:{binding['HostPort']}"
    return None


def info_from_attrs(attrs: Mapping[str, Any]) -> SandboxInfo:
    """A ``SandboxInfo`` from a container's inspect data."""
    config = attrs.get("Config") or {}
    labels: dict[str, str] = dict(config.get("Labels") or {})
    status = str((attrs.get("State") or {}).get("Status") or "unknown")
    return SandboxInfo(
        id=str(attrs.get("Id", "")),
        provider=PROVIDER_NAME,
        status=status,
        image=str(config.get("Image") or ""),
        owner=labels.get(LABEL_OWNER),
        task_id=labels.get(LABEL_TASK_ID),
        url=(published_url(attrs) or network_url(attrs)) if status == "running" else None,
        created_at=_parse_time(labels.get(LABEL_CREATED_AT)),
        expires_at=_parse_time(labels.get(LABEL_EXPIRES_AT)),
        labels=labels,
    )


def _helper_labels(component: str) -> dict[str, str]:
    until = datetime.now(UTC) + HELPER_MAX_AGE
    return {LABEL_MANAGED: "true", LABEL_COMPONENT: component, LABEL_EXPIRES_AT: until.isoformat()}


def _container_name(task_id: str) -> str:
    safe = "".join(ch for ch in task_id if ch.isalnum() or ch in "-_")[:36] or "task"
    return f"cf-{safe}-{uuid.uuid4().hex[:6]}"


class _TooSlow(Exception):
    """Something did not end in the time it had."""


class DockerSandboxProvider:
    """``SandboxProvider`` on the local Docker daemon. Also answers ``cf doctor``'s Docker questions."""

    name = PROVIDER_NAME

    def __init__(
        self,
        *,
        client_factory: Callable[[], docker.DockerClient] = connect,
        clock: Clock | None = None,
        probe: Probe = http_status,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        extra_hosts: Mapping[str, str] | None = None,
        egress: EgressManager | None = None,
    ) -> None:
        """``extra_hosts`` adds ``/etc/hosts`` entries to every sandbox. Off by default: sandboxes get no route to the
        host. Tests that run a model on the host pass ``{"host.docker.internal": "host-gateway"}``, which Linux needs
        (Docker Desktop provides that name itself).

        ``egress`` makes the internal network and egress proxies for ``allowlist`` sandboxes (default settings when
        omitted); see ``codefactory.sandbox.network``."""
        self._egress = egress or EgressManager()
        self._client_factory = client_factory
        self._extra_hosts = dict(extra_hosts or {})
        self._clock: Clock = clock or SystemClock()
        self._probe = probe
        self._sleep = sleep
        self._client: docker.DockerClient | None = None
        self._client_lock = threading.Lock()
        self._slow_caches: dict[str, int] = {}  # by volume: how often in a row it could not be measured in time

    # ------------------------------------------------------------------------------------------------ plumbing

    def _docker(self) -> docker.DockerClient:
        """The client, connected on first use. Thread-safe; called from worker threads."""
        with self._client_lock:
            if self._client is None:
                self._client = self._client_factory()
            return self._client

    async def _run[T](self, fn: Callable[[], T], *, code: str = "docker_error", doing: str = "talk to Docker") -> T:
        """Run a Docker call in a thread. Every failure leaves as a ``SandboxError``.

        ``SandboxError`` raised inside ``fn`` passes through. A Docker API error becomes ``code``; a lost connection
        (the SDK raises ``requests`` errors, which are ``OSError``) becomes ``docker_unavailable``.
        """
        try:
            return await asyncio.to_thread(fn)
        except SandboxError:
            raise
        except docker.errors.APIError as error:
            raise SandboxError(code, f"Docker could not {doing}: {error.explanation or error}") from error
        except (docker.errors.DockerException, OSError) as error:
            raise SandboxError(
                "docker_unavailable", "Lost the connection to Docker. Check that Docker is running.", retryable=True
            ) from error

    def _managed(self, sandbox_id: str) -> Container | None:
        """The container, if it exists and is a Code Factory sandbox. Never touches other containers."""
        try:
            container = self._docker().containers.get(sandbox_id)
        except docker.errors.NotFound:
            return None
        if (container.labels or {}).get(LABEL_MANAGED) != "true":
            return None
        return container

    async def close(self) -> None:
        """Close the Docker connection. The provider reconnects if used again."""
        with self._client_lock:
            client, self._client = self._client, None
        if client is not None:
            await asyncio.to_thread(client.close)

    # ------------------------------------------------------------------------------------------------ provider

    async def create(self, spec: SandboxSpec, *, owner: str, task_id: str) -> SandboxHandle:
        session_key = secrets.token_urlsafe(32)
        created_at = self._clock.now()
        expires_at = created_at + timedelta(seconds=spec.ttl_seconds)
        labels = build_labels(spec, owner=owner, task_id=task_id, created_at=created_at, expires_at=expires_at)
        proxy_url: str | None = None
        if spec.network.mode == "allowlist":
            allow = spec.network.allow
            proxy_url = await self._run(
                lambda: self._egress.ensure(self._docker(), allow),
                code="egress_proxy_failed",
                doing="start the sandbox network's egress proxy",
            )
        kwargs = build_run_kwargs(
            spec,
            labels=labels,
            session_key=session_key,
            name=_container_name(task_id),
            extra_hosts=self._extra_hosts,
            proxy_url=proxy_url,
            network=self._egress.network,
        )

        # The allowlist network has no route out but its proxy; an open one is cut off from private addresses (D-45).
        blocked = spec.network.mode == "open" and spec.network.private == "blocked"
        firewall = (
            firewall_args(spec.network.private_allow, block=[*spec.network.block, *own_addresses()])
            if blocked
            else None
        )

        abandoned = threading.Event()
        work = asyncio.ensure_future(
            self._run(
                lambda: self._create_sync(kwargs, abandoned, firewall=firewall),
                code="sandbox_create_failed",
                doing="start the sandbox",
            )
        )
        try:
            container_id, url = await asyncio.shield(work)
        except asyncio.CancelledError:
            # The thread cannot be stopped. It checks ``abandoned`` once the container exists and removes it itself,
            # which also works while ``asyncio.run`` is shutting down (the executor waits for the thread). If the
            # thread has already returned, the done-callback removes the container instead.
            abandoned.set()
            work.add_done_callback(self._remove_abandoned)
            raise
        log.info("sandbox_created", sandbox_id=container_id[:12], url=url, image=spec.image)
        return SandboxHandle(
            id=container_id,
            provider=PROVIDER_NAME,
            url=url,
            session_key=SecretStr(session_key),
            created_at=created_at,
            expires_at=expires_at,
        )

    def _create_sync(
        self, kwargs: dict[str, Any], abandoned: threading.Event | None = None, *, firewall: list[str] | None = None
    ) -> tuple[str, str]:
        client = self._docker()
        image = str(kwargs["image"])
        try:
            found = client.images.get(image)  # containers.run would otherwise try to pull a missing image
        except docker.errors.ImageNotFound as error:
            raise SandboxError(
                "image_not_found", f"The sandbox image {image} is not here. Build it: sandbox-image/build.sh"
            ) from error
        if kwargs.get("volumes") and (found.labels or {}).get(IMAGE_LABEL_PACKAGE_CACHE) != "1":
            log.warning("package_cache_unsupported", image=image, fix="rebuild the image: sandbox-image/build.sh")
            kwargs = without_package_cache(kwargs)
        for volume in kwargs.get("volumes") or {}:
            self._ensure_cache_volume(client, str(volume))
        # A container whose port Docker never shows is replaced once: on a busy Docker Desktop the port forwarder can
        # miss one while the next container starts fine.
        for attempt in (1, 2):
            try:
                return self._start_container(client, kwargs, image, abandoned, firewall)
            except _PortNotPublished:
                if attempt == 2:
                    raise SandboxError(
                        "sandbox_create_failed",
                        "Docker did not publish the sandbox's port on 127.0.0.1 (or give it an address), twice.",
                    ) from None
                log.warning("sandbox_port_not_published", name=kwargs.get("name"), retrying=True)
        raise AssertionError("unreachable")

    def _start_container(
        self,
        client: docker.DockerClient,
        kwargs: dict[str, Any],
        image: str,
        abandoned: threading.Event | None,
        firewall: list[str] | None = None,
    ) -> tuple[str, str]:
        try:
            container: Container = client.containers.run(**kwargs)
        except docker.errors.ImageNotFound as error:
            raise SandboxError(
                "image_not_found", f"The sandbox image {image} is not here. Build it: sandbox-image/build.sh"
            ) from error
        except docker.errors.APIError:
            # run = create + start. If start failed, the container exists in "created" state and auto_remove never
            # fires; remove it by its (unique) name. The original error is the one to report.
            with contextlib.suppress(docker.errors.DockerException, OSError):
                self._remove_sync(str(kwargs["name"]))
            raise
        try:
            if abandoned is not None and abandoned.is_set():
                raise SandboxError("sandbox_create_cancelled", "Sandbox creation was cancelled.")
            if firewall is not None:
                self._set_firewall(client, container.id or "", image, firewall, name=f"{kwargs['name']}-net")
            return container.id or "", self._read_url(container)
        except BaseException:
            self._remove_sync(container.id or "")
            raise

    @staticmethod
    def _set_firewall(
        client: docker.DockerClient, container_id: str, image: str, args: list[str], *, name: str
    ) -> None:
        """Cut the sandbox off from private addresses (``firewall.py``), before anything runs in it. Fails closed."""
        detail = ""
        try:
            helper = client.containers.run(
                image=image,
                name=name,
                entrypoint=["sh"],
                command=args,
                network_mode=f"container:{container_id}",
                user="root",
                cap_drop=["ALL"],
                cap_add=["NET_ADMIN", "NET_RAW"],
                security_opt=["no-new-privileges"],
                labels=_helper_labels("firewall"),
                detach=True,
            )
            # The exit code is the answer: what a container printed cannot be read back with every log driver.
            if int(helper.wait(timeout=FIREWALL_WAIT_S)["StatusCode"]) == 0:
                return
            with contextlib.suppress(Exception):
                detail = helper.logs(tail=5).decode("utf-8", "replace")[-300:]
        except (docker.errors.DockerException, OSError) as error:
            detail = type(error).__name__
        finally:
            # By name: a helper Docker created but could not start never came back from run().
            with contextlib.suppress(docker.errors.DockerException, OSError):
                client.api.remove_container(name, force=True)
        log.error("sandbox_firewall_failed", sandbox_id=container_id[:12], detail=detail)
        raise SandboxError(
            "sandbox_firewall_failed",
            "The sandbox could not be cut off from this computer's private network, so it was not used. Rebuild the "
            "sandbox image (sandbox-image/build.sh), or set CF_SANDBOX_PRIVATE_NETWORK=open to run without.",
        )

    @staticmethod
    def _ensure_cache_volume(client: docker.DockerClient, name: str) -> None:
        """A user's package cache volume, made once with our labels (Docker would make an unlabelled one)."""
        try:
            client.volumes.get(name)
        except docker.errors.NotFound:
            client.volumes.create(name=name, labels={LABEL_MANAGED: "true", LABEL_COMPONENT: LABEL_COMPONENT_CACHE})

    def _read_url(self, container: Container) -> str:
        """The published 127.0.0.1 port, read back from Docker (it can lag the start by a moment)."""
        deadline = time.monotonic() + PORT_WAIT_S
        while True:
            try:
                container.reload()
            except docker.errors.NotFound:
                raise SandboxError(
                    "sandbox_exited", "The sandbox stopped right after starting. Run sandbox-image/smoke.sh."
                ) from None
            state = cast(dict[str, Any], container.attrs.get("State") or {})
            if state.get("Status") in ("exited", "dead"):
                raise SandboxError(
                    "sandbox_exited",
                    f"The sandbox stopped right after starting (exit code {state.get('ExitCode', '?')}). "
                    "Run sandbox-image/smoke.sh.",
                )
            url = published_url(container.attrs) or network_url(container.attrs, self._egress.network)
            if url:
                return url
            if time.monotonic() >= deadline:
                raise _PortNotPublished
            time.sleep(PORT_POLL_S)

    def _remove_abandoned(self, work: asyncio.Future[tuple[str, str]]) -> None:
        if work.cancelled() or work.exception() is not None:
            return
        container_id, _ = work.result()
        log.warning("sandbox_abandoned", sandbox_id=container_id[:12])
        # Not a daemon thread: the interpreter waits for it at exit, so the removal is not cut short.
        threading.Thread(target=self._remove_sync, args=(container_id,), name="codefactory-sandbox-cleanup").start()

    def _remove_sync(self, sandbox_id: str) -> None:
        container = self._managed(sandbox_id)
        if container is None:
            return
        try:
            container.remove(force=True)
        except docker.errors.NotFound:
            pass
        except docker.errors.APIError as error:
            if error.status_code != 409:  # 409: removal already in progress (auto_remove)
                raise

    async def wait_ready(self, handle: SandboxHandle, *, timeout_s: float = 120) -> None:
        deadline = self._clock.monotonic() + timeout_s
        delay = READY_FIRST_POLL_S
        ready_url = f"{handle.url}/ready"
        while True:
            if await asyncio.to_thread(self._probe, ready_url) == 200:
                break
            if not await self._run(lambda: self._is_running(handle.id), doing="inspect the sandbox"):
                await self._fail_not_ready(handle, "The sandbox stopped before the agent-server was ready.")
            if self._clock.monotonic() >= deadline:
                await self._fail_not_ready(handle, f"The agent-server was not ready after {timeout_s:.0f}s.")
            await self._sleep(delay)
            delay = min(delay * 2, READY_POLL_S)
        # /server_info is public; it answering proves the API (not only the health route) is up.
        if await asyncio.to_thread(self._probe, f"{handle.url}/server_info") != 200:
            await self._fail_not_ready(handle, "The agent-server is up but /server_info does not answer.")
        log.info("sandbox_ready", sandbox_id=handle.id[:12])

    def _is_running(self, sandbox_id: str) -> bool:
        container = self._managed(sandbox_id)
        if container is None:
            return False
        container.reload()
        return container.status in {"created", "running"}

    async def _fail_not_ready(self, handle: SandboxHandle, reason: str) -> None:
        try:
            tail = await self.logs(handle.id, tail=READY_LOG_LINES)
        except SandboxError:
            tail = ""
        tail = tail.replace(handle.session_key.get_secret_value(), "[REDACTED]")
        try:
            await self.destroy(handle.id)
        except SandboxError:
            log.warning("sandbox_destroy_failed", sandbox_id=handle.id[:12])
        message = reason if not tail.strip() else f"{reason} Last log lines:\n{tail.rstrip()}"
        raise SandboxError("sandbox_not_ready", message)

    async def destroy(self, sandbox_id: str) -> None:
        await self._run(
            lambda: self._remove_sync(sandbox_id), code="sandbox_destroy_failed", doing="remove the sandbox"
        )
        log.info("sandbox_destroyed", sandbox_id=sandbox_id[:12])

    async def list(self, *, owner: str | None = None) -> list[SandboxInfo]:
        filters = [f"{LABEL_MANAGED}=true"]
        if owner is not None:
            filters.append(f"{LABEL_OWNER}={owner}")

        def query() -> list[SandboxInfo]:
            # ignore_removed: a container removed between the listing and its inspection (a live app being stopped)
            # made the whole list fail with 404, and with it the reaper's sweep.
            containers = self._docker().containers.list(all=True, filters={"label": filters}, ignore_removed=True)
            return [info_from_attrs(container.attrs) for container in containers]

        infos = await self._run(query, doing="list sandboxes")
        return sorted(infos, key=lambda info: (info.created_at is None, info.created_at or self._clock.now(), info.id))

    async def live_url(self, sandbox_id: str) -> str | None:
        """The live port published on 127.0.0.1, or the sandbox's address on its network (allowlist mode)."""

        def read() -> str | None:
            container = self._managed(sandbox_id)
            if container is None:
                return None
            attrs = container.attrs
            published = published_url(attrs, LIVE_PORT)
            if published:
                return published
            on_network = network_url(attrs, self._egress.network)
            return on_network.rsplit(":", 1)[0] + ":" + LIVE_PORT.split("/")[0] if on_network else None

        return await self._run(read, code="sandbox_inspect_failed", doing="find the sandbox's live port")

    async def disk_used(self, sandbox_id: str, *, with_cache: bool = True) -> DiskUse | None:
        def read() -> DiskUse | None:
            client = self._docker()
            found = cast(
                list[dict[str, Any]],
                client.api.containers(
                    all=True, size=True, filters={"id": sandbox_id, "label": f"{LABEL_MANAGED}=true"}
                ),
            )
            if not found:
                return None
            written = int(found[0].get("SizeRw") or 0)
            volumes = [
                str(mount["Name"])
                for mount in found[0].get("Mounts") or []
                if mount.get("Destination") == CACHE_MOUNT and mount.get("Name")
            ]
            if not with_cache or not volumes:
                return DiskUse(written)
            return DiskUse(written, self._cache_use(client, volumes[0], str(found[0].get("Image") or "")))

        return await self._run(read, code="sandbox_disk_unknown", doing="measure the sandbox's disk use")

    async def stopped_by(self, sandbox_id: str) -> StoppedBy | None:
        """A command over the memory limit is killed alone (sandbox-image/nodump); only when the agent-server itself was
        chosen is the sandbox gone. The disk limit is kept by whoever asks ``disk_used``."""

        def read() -> StoppedBy | None:
            container = self._managed(sandbox_id)
            if container is None:
                return "gone"
            state = cast(dict[str, Any], container.attrs.get("State") or {})
            if state.get("Status") not in {"exited", "dead"}:
                return None
            if not state.get("OOMKilled") and state.get("ExitCode") == SIGKILLED:
                time.sleep(OOM_NOTED_AFTER_S)  # Docker notes that it was for its memory a moment after the end
                container = self._managed(sandbox_id)
                state = cast(dict[str, Any], container.attrs.get("State") or {}) if container is not None else {}
            return "memory" if state.get("OOMKilled") else "other"

        return await self._run(read, code="sandbox_inspect_failed", doing="look at the sandbox")

    def _cache_use(self, client: docker.DockerClient, volume: str, image: str) -> int | None:
        """Bytes in a package cache; None when they cannot be told now: what the sandbox wrote itself counts anyway."""
        try:
            size = self._cache_size(client, volume, image)
        except _TooSlow:
            slow = self._slow_caches[volume] = self._slow_caches.get(volume, 0) + 1
            log.warning("package_cache_slow", volume=volume, times=slow)
            return CACHE_FULL if slow >= CACHE_SLOW_MAX else None
        except (SandboxError, docker.errors.DockerException, OSError) as error:
            log.warning("package_cache_not_measured", volume=volume, error=type(error).__name__)
            return None
        self._slow_caches.pop(volume, None)
        return size

    @staticmethod
    def _cache_size(client: docker.DockerClient, volume: str, image: str) -> int:
        """Bytes in a package cache, measured by a container of its own: what runs in the sandbox can hide its files
        from a process there, or stop it."""
        name = f"{volume}-du-{uuid.uuid4().hex[:6]}"
        try:
            helper = client.containers.run(
                image=image,
                name=name,
                entrypoint=["du"],
                command=["-sx", "--block-size=1", CACHE_MOUNT],
                user="root",
                network_mode="none",
                read_only=True,
                cap_drop=["ALL"],
                cap_add=["DAC_READ_SEARCH"],  # reads every folder, whatever its owner allows
                security_opt=["no-new-privileges"],
                mem_limit="256m",
                pids_limit=16,
                volumes={volume: {"bind": CACHE_MOUNT, "mode": "ro"}},
                labels=_helper_labels("disk"),
                log_config=LogConfig(type="json-file", config={"max-size": "1m"}),  # read back below
                detach=True,
            )
            # Files that go away while it measures make du's exit code 1; the total is still printed, last.
            began = time.monotonic()
            try:
                helper.wait(timeout=CACHE_MEASURE_S)
            except OSError as error:  # what ``requests`` raises, for a lost connection to Docker too
                if time.monotonic() - began < CACHE_MEASURE_S * 0.9:
                    raise
                raise _TooSlow from error
            return int(helper.logs(stdout=True, stderr=False, tail=1).split()[0])
        except (IndexError, ValueError) as error:
            raise SandboxError("sandbox_disk_unknown", "The package cache could not be measured.") from error
        finally:
            with contextlib.suppress(docker.errors.DockerException, OSError):
                client.api.remove_container(name, force=True)

    async def drop_old_caches(self) -> list[str]:
        """Those older than ``CACHE_MAX_AGE``. One in use stays until the next time."""

        def drop() -> list[str]:
            client = self._docker()
            before = self._clock.now() - CACHE_MAX_AGE
            dropped: list[str] = []
            for volume in client.volumes.list(filters={"label": f"{LABEL_COMPONENT}={LABEL_COMPONENT_CACHE}"}):
                created = _parse_time(str(volume.attrs.get("CreatedAt") or ""))
                if created is not None and created < before and self._drop_cache(client, str(volume.name)):
                    dropped.append(str(volume.name))
            return dropped

        return await self._run(drop, doing="remove old package caches")

    async def drop_cache(self, volume: str) -> bool:
        return await self._run(lambda: self._drop_cache(self._docker(), volume), doing="remove a package cache")

    @staticmethod
    def _drop_cache(client: docker.DockerClient, name: str) -> bool:
        """Remove a package cache volume, unless it is in use or not one of ours."""
        with contextlib.suppress(docker.errors.APIError):
            volume = client.volumes.get(name)
            if (volume.attrs.get("Labels") or {}).get(LABEL_COMPONENT) == LABEL_COMPONENT_CACHE:
                volume.remove()
                return True
        return False

    async def logs(self, sandbox_id: str, *, tail: int = 200) -> str:
        def read() -> str:
            container = self._managed(sandbox_id)
            if container is None:
                raise SandboxError("sandbox_not_found", "That sandbox does not exist (any more).")
            raw = container.logs(stdout=True, stderr=True, tail=tail)
            return raw.decode("utf-8", errors="replace")

        return redact_text(await self._run(read, code="sandbox_logs_failed", doing="read the sandbox's logs"))

    # ------------------------------------------------------------------------------------------------ doctor

    async def docker_version(self) -> str:
        """The Docker server version. Raises ``SandboxError(code="docker_unavailable")`` when unreachable."""
        version = await self._run(lambda: self._docker().version(), doing="report its version")
        return str(version.get("Version", "unknown"))

    async def image_labels(self, image: str) -> dict[str, str] | None:
        """The image's labels, or None when it is not on this machine."""

        def read() -> dict[str, str] | None:
            try:
                found = self._docker().images.get(image)
            except docker.errors.ImageNotFound:
                return None
            return dict(found.labels or {})

        return await self._run(read, doing="inspect the image")
