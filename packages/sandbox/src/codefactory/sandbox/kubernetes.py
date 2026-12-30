"""``KubernetesSandboxProvider``: one Pod per task in a dedicated namespace (brief 02 §3 WS-K, step 6).

Plain httpx against the Kubernetes REST API, no client library. Every sandbox is four objects with the same name
``cf-<task>-<random>``:

- a **Secret** holding ``SESSION_API_KEY`` (the key never appears in the Pod spec, on a command line or in a log);
- a **NetworkPolicy** built from ``SandboxSpec.network``: ingress only from worker pods on 8000; egress to DNS and the
  worker's model proxy, plus the internet minus private ranges (``open``) or only the egress proxy (``allowlist``);
- the **Pod**: non-root (UID 10001), ``runAsNonRoot``, ``allowPrivilegeEscalation: false``, capabilities drop ALL,
  seccomp ``RuntimeDefault``, no service-account token, no service links, CPU and memory from the spec, optional
  ``runtimeClassName`` (gVisor, Kata), ``activeDeadlineSeconds`` as a backstop for the TTL;
- a ClusterIP **Service** on port 8000. The handle's URL is ``http://<name>.<namespace>.svc:8000``, so the worker must
  run inside the cluster (or have a route to cluster services).

The Secret and NetworkPolicy are created *before* the Pod (no window where the Pod runs without its policy or key),
then get an owner reference to the Pod; the Service is created with one. Deleting the Pod therefore garbage-collects
the rest, and ``destroy`` also deletes all four by name in case an owner reference was never set.

Labels mirror the Docker driver: ``codefactory.managed``, ``.owner``, ``.task_id`` as Kubernetes labels (values that
are not valid label values are replaced by a hash), and the exact Docker-style label map, timestamps included, in the
``codefactory.labels`` annotation. ``list`` and ``SandboxInfo.labels`` read the annotation.

Unverified on a real cluster: tested against a fake API server only (see docs/handoffs/ws-k.md).
"""

from __future__ import annotations

import asyncio
import base64
import builtins
import contextlib
import dataclasses
import hashlib
import ipaddress
import json
import re
import secrets
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal, NoReturn, cast

import httpx
from pydantic import SecretStr

from codefactory.contracts import NetworkPolicy, SandboxHandle, SandboxSpec
from codefactory.core import Clock, SandboxError, Settings, SystemClock, get_logger, redact_text
from codefactory.core.text import parse_object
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
from codefactory.sandbox.docker_provider import DEFAULT_ENV, build_labels, session_key_hash
from codefactory.sandbox.firewall import BLOCKED_V4, BLOCKED_V6, check_blocks
from codefactory.sandbox.kubernetes_config import KubeConfig, load_kube_config

log = get_logger(__name__)

PROVIDER_NAME = "kubernetes"
CONTAINER_NAME = "agent-server"
AGENT_SERVER_PORT = 8000
LIVE_PORT = 9000  # cf-live's forwarder: the web app the agent shares, reached by the live gateway
# The Secret holds only the session key's SHA-256 (the agent-server's OH_SESSION_API_KEY_HASHES_0): neither the pod's
# environment nor the agent-server's memory holds the key itself (harness eval F2).
SESSION_KEY_NAME = "OH_SESSION_API_KEY_HASHES_0"
_SESSION_KEY_VARS = ("SESSION_API_KEY", "OH_SESSION_API_KEYS_", "OH_SESSION_API_KEY_HASHES_")
SANDBOX_UID = 10001
"""The ``openhands`` user of the agent-server image (sandbox-image/README.md)."""

LABEL_SANDBOX = "codefactory.sandbox"
"""Kubernetes label with the sandbox's name: the Service and NetworkPolicy select the Pod by it."""
ANNOTATION_LABELS = "codefactory.labels"
"""Annotation holding the Docker-style label map as JSON (exact owner, task id and timestamps)."""
COMMON_LABELS: dict[str, str] = {
    "app.kubernetes.io/name": "codefactory-sandbox",
    "app.kubernetes.io/managed-by": "codefactory",
}

READY_LOG_LINES = 50
PROBE_TIMEOUT_S = 2.0
TTL_GRACE_S = 600
"""``activeDeadlineSeconds`` = TTL + this: the reaper normally acts first; Kubernetes kills the Pod if it does not."""

# The same networks a Docker sandbox cannot reach (D-45). NetworkPolicies take no IPv4 addresses written as IPv6.
DEFAULT_BLOCKED_CIDRS: tuple[str, ...] = BLOCKED_V4
DEFAULT_BLOCKED_CIDRS_V6: tuple[str, ...] = tuple(net for net in BLOCKED_V6 if not net.startswith("::ffff:"))

IMAGE_PULL_FAILURES = frozenset({"ImagePullBackOff", "InvalidImageName", "ErrImageNeverPull"})
FATAL_WAITING = frozenset(
    {"CreateContainerConfigError", "CreateContainerError", "CrashLoopBackOff", "RunContainerError"}
)

_LABEL_VALUE = re.compile(r"^(([A-Za-z0-9][-A-Za-z0-9_.]*)?[A-Za-z0-9])?$")
_LABEL_KEY_NAME = re.compile(r"^[A-Za-z0-9]([-A-Za-z0-9_.]*[A-Za-z0-9])?$")
_LABEL_KEY_PREFIX = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$")
_SANDBOX_NAME = re.compile(r"^cf-[a-z0-9]([-a-z0-9]{0,58}[a-z0-9])?$")

AsyncProbe = Callable[[str], Awaitable[int | None]]
"""GET a URL and return the HTTP status, or None when nothing answers."""


async def http_status(url: str) -> int | None:
    """The default probe: a plain GET with a short timeout, used on the sandbox's in-cluster Service URL."""
    try:
        async with httpx.AsyncClient(timeout=PROBE_TIMEOUT_S) as client:
            response = await client.get(url)
            return response.status_code
    except httpx.HTTPError:
        return None


# ------------------------------------------------------------------------------------------------------------ naming


def label_value(value: str) -> str:
    """``value`` when it is a valid Kubernetes label value, else ``h-`` + a hash of it (the exact value stays in the
    ``codefactory.labels`` annotation)."""
    if len(value) <= 63 and _LABEL_VALUE.match(value):
        return value
    return "h-" + hashlib.sha256(value.encode("utf-8")).hexdigest()[:40]


def is_label_key(key: str) -> bool:
    """True for a valid Kubernetes label key (``[prefix/]name``)."""
    prefix, _, name = key.rpartition("/")
    if prefix and (len(prefix) > 253 or not _LABEL_KEY_PREFIX.match(prefix)):
        return False
    return 0 < len(name) <= 63 and _LABEL_KEY_NAME.match(name) is not None


def sandbox_name(task_id: str) -> str:
    """``cf-<task id, DNS-safe, ≤ 40 chars>-<6 hex>``: a valid Pod, Secret, Service and NetworkPolicy name."""
    safe = re.sub(r"[^a-z0-9-]+", "-", task_id.lower())[:40].strip("-") or "task"
    return f"cf-{safe}-{uuid.uuid4().hex[:6]}"


def is_sandbox_name(value: str) -> bool:
    """True for names this provider makes. ``destroy`` and ``logs`` touch nothing else."""
    return len(value) <= 63 and _SANDBOX_NAME.match(value) is not None


def kube_labels(name: str, docker_labels: Mapping[str, str]) -> dict[str, str]:
    """Kubernetes labels for every object of one sandbox: valid spec labels, ours (encoded) and the sandbox name."""
    labels = {
        key: value
        for key, value in docker_labels.items()
        if is_label_key(key) and label_value(value) == value and key not in {LABEL_CREATED_AT, LABEL_EXPIRES_AT}
    }
    labels.update(COMMON_LABELS)
    labels[LABEL_MANAGED] = "true"
    labels[LABEL_OWNER] = label_value(docker_labels[LABEL_OWNER])
    labels[LABEL_TASK_ID] = label_value(docker_labels[LABEL_TASK_ID])
    labels[LABEL_SANDBOX] = name
    return labels


# ----------------------------------------------------------------------------------------------------------- objects


@dataclass(frozen=True)
class PeerSelector:
    """Pods in one namespace, selected by labels: a NetworkPolicy peer."""

    namespace: str
    labels: Mapping[str, str]

    def peer(self) -> dict[str, Any]:
        return {
            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": self.namespace}},
            "podSelector": {"matchLabels": dict(self.labels)},
        }


@dataclass(frozen=True)
class EgressProxy:
    """The egress proxy that ``allowlist`` sandboxes must use (deploy/k8s/egress-proxy.yaml)."""

    url: str
    """As sandboxes reach it, e.g. ``http://codefactory-egress-proxy.codefactory.svc:3128``."""
    pods: PeerSelector
    port: int = 3128


DEPLOYED_LIVE_GATEWAY = PeerSelector("codefactory", {"app.kubernetes.io/name": "codefactory-live-gateway"})
DEPLOYED_EGRESS_PROXY = EgressProxy(
    url="http://codefactory-egress-proxy.codefactory.svc:3128",
    pods=PeerSelector("codefactory", {"app.kubernetes.io/name": "codefactory-egress-proxy"}),
)


@dataclass(frozen=True)
class KubernetesOptions:
    """Cluster-specific choices. The defaults match the manifests in ``deploy/k8s/``."""

    namespace: str = "codefactory-sandboxes"
    runtime_class: str | None = None
    workers: PeerSelector = field(
        default_factory=lambda: PeerSelector("codefactory", {"app.kubernetes.io/name": "codefactory-worker"})
    )
    """Pods allowed to call the agent-server (ingress on 8000) and serving the model proxy (egress)."""
    model_proxy_port: int | None = 8790
    """Port of the model proxy on worker pods; sandboxes may reach it in both modes. None: no such rule."""
    dns: PeerSelector = field(default_factory=lambda: PeerSelector("kube-system", {"k8s-app": "kube-dns"}))
    egress_proxy: EgressProxy | None = None
    live_gateway: PeerSelector | None = None
    """Pods allowed to call a sandbox's live port (deploy/k8s/live-gateway.yaml). None: apps are not shared."""
    live_max_s: int = 0
    """How long a live app may outlive its task: a Pod's deadline cannot be moved later, so it includes this."""
    open_egress_except: tuple[str, ...] = DEFAULT_BLOCKED_CIDRS
    open_egress_except_v6: tuple[str, ...] = DEFAULT_BLOCKED_CIDRS_V6
    run_as_user: int = SANDBOX_UID
    cpu_request_ratio: float = 0.5
    """CPU request = limit × this (agents mostly wait on the model). Memory request always equals the limit."""
    image_pull_policy: Literal["Always", "IfNotPresent", "Never"] = "IfNotPresent"
    image_pull_secrets: tuple[str, ...] = ()
    node_selector: Mapping[str, str] = field(default_factory=dict[str, str])
    tolerations: tuple[Mapping[str, Any], ...] = ()
    service_url: str = "http://{name}.{namespace}.svc:{port}"


def owner_reference(pod_name: str, pod_uid: str) -> dict[str, Any]:
    """Points a dependent object at its Pod, so deleting the Pod garbage-collects it."""
    return {"apiVersion": "v1", "kind": "Pod", "name": pod_name, "uid": pod_uid}


def build_secret(name: str, namespace: str, labels: Mapping[str, str], session_key: str) -> dict[str, Any]:
    encoded = base64.b64encode(session_key_hash(session_key).encode("utf-8")).decode("ascii")
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": name, "namespace": namespace, "labels": dict(labels)},
        "type": "Opaque",
        "data": {SESSION_KEY_NAME: encoded},
    }


def proxy_env(policy: NetworkPolicy, options: KubernetesOptions) -> dict[str, str]:
    """Proxy variables for ``allowlist`` sandboxes (empty for ``open``)."""
    if policy.mode != "allowlist" or options.egress_proxy is None:
        return {}
    url = options.egress_proxy.url
    no_proxy = "localhost,127.0.0.1,.svc,.svc.cluster.local"
    return {
        "HTTP_PROXY": url,
        "HTTPS_PROXY": url,
        "http_proxy": url,
        "https_proxy": url,
        "NO_PROXY": no_proxy,
        "no_proxy": no_proxy,
    }


def build_network_policy(
    name: str, namespace: str, labels: Mapping[str, str], policy: NetworkPolicy, options: KubernetesOptions
) -> dict[str, Any]:
    """Ingress only from workers on 8000, and from the live gateway on the live port. Egress: DNS and the model proxy
    always; then the internet minus private ranges (``open``) or only the egress proxy (``allowlist``). Needs a CNI
    that enforces NetworkPolicy."""
    tcp = "TCP"
    egress: list[dict[str, Any]] = [
        {"to": [options.dns.peer()], "ports": [{"protocol": "UDP", "port": 53}, {"protocol": tcp, "port": 53}]}
    ]
    if options.model_proxy_port is not None:
        egress.append({"to": [options.workers.peer()], "ports": [{"protocol": tcp, "port": options.model_proxy_port}]})
    if policy.mode == "allowlist":
        if options.egress_proxy is None:
            raise SandboxError(
                "network_policy_unsupported",
                "This sandbox needs the allowlist network mode, but no egress proxy is configured for Kubernetes.",
            )
        proxy = options.egress_proxy
        egress.append({"to": [proxy.pods.peer()], "ports": [{"protocol": tcp, "port": proxy.port}]})
    else:
        # The operator's own blocks (CF_SANDBOX_BLOCK) too: the public addresses of their other servers, say.
        blocks = [ipaddress.ip_network(block) for block in check_blocks(policy.block)]
        v4 = [*options.open_egress_except, *(str(b) for b in blocks if b.version == 4)]
        v6 = [*options.open_egress_except_v6, *(str(b) for b in blocks if b.version == 6)]
        egress.append(
            {
                "to": [
                    {"ipBlock": {"cidr": "0.0.0.0/0", "except": list(dict.fromkeys(v4))}},
                    {"ipBlock": {"cidr": "::/0", "except": list(dict.fromkeys(v6))}},
                ]
            }
        )
    ingress = [{"from": [options.workers.peer()], "ports": [{"protocol": tcp, "port": AGENT_SERVER_PORT}]}]
    if options.live_gateway is not None:
        ingress.append({"from": [options.live_gateway.peer()], "ports": [{"protocol": tcp, "port": LIVE_PORT}]})
    return {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {"name": name, "namespace": namespace, "labels": dict(labels)},
        "spec": {
            "podSelector": {"matchLabels": {LABEL_SANDBOX: name}},
            "policyTypes": ["Ingress", "Egress"],
            "ingress": ingress,
            "egress": egress,
        },
    }


def build_pod(
    spec: SandboxSpec,
    *,
    name: str,
    labels: Mapping[str, str],
    docker_labels: Mapping[str, str],
    options: KubernetesOptions,
) -> dict[str, Any]:
    """The hardened Pod. The session key's hash comes from the sandbox's Secret; ``spec.env`` may not set any session
    key variable."""
    env_values = {
        **DEFAULT_ENV,
        **{k: v for k, v in spec.env.items() if not k.startswith(_SESSION_KEY_VARS)},
        **proxy_env(spec.network, options),
    }
    env: list[dict[str, Any]] = [{"name": key, "value": value} for key, value in env_values.items()]
    env.append({"name": SESSION_KEY_NAME, "valueFrom": {"secretKeyRef": {"name": name, "key": SESSION_KEY_NAME}}})

    cpu_limit = max(1, round(spec.cpus * 1000))
    cpu_request = max(1, round(cpu_limit * options.cpu_request_ratio))
    memory = f"{spec.memory_mb}Mi"
    disk = f"{spec.disk_mb}Mi"  # the kubelet evicts a pod over it
    limits: dict[str, str] = {"cpu": f"{cpu_limit}m", "memory": memory, "ephemeral-storage": disk}
    requests: dict[str, str] = {"cpu": f"{cpu_request}m", "memory": memory, "ephemeral-storage": disk}

    pod_spec: dict[str, Any] = {
        "restartPolicy": "Never",
        "automountServiceAccountToken": False,
        "enableServiceLinks": False,
        "hostNetwork": False,
        "hostPID": False,
        "hostIPC": False,
        "terminationGracePeriodSeconds": 10,
        "activeDeadlineSeconds": spec.ttl_seconds + TTL_GRACE_S + (options.live_max_s if options.live_gateway else 0),
        "securityContext": {
            "runAsNonRoot": True,
            "runAsUser": options.run_as_user,
            "runAsGroup": options.run_as_user,
            "fsGroup": options.run_as_user,
            "seccompProfile": {"type": "RuntimeDefault"},
        },
        "containers": [
            {
                "name": CONTAINER_NAME,
                "image": spec.image,
                "imagePullPolicy": options.image_pull_policy,
                "ports": [
                    {"name": name, "containerPort": port, "protocol": "TCP"} for name, port in _ports(options).items()
                ],
                "env": env,
                "resources": {"limits": limits, "requests": requests},
                "securityContext": {
                    "allowPrivilegeEscalation": False,
                    "privileged": False,
                    "runAsNonRoot": True,
                    "capabilities": {"drop": ["ALL"]},
                    "seccompProfile": {"type": "RuntimeDefault"},
                },
                "readinessProbe": {
                    "httpGet": {"path": "/ready", "port": AGENT_SERVER_PORT},
                    "periodSeconds": 2,
                    "timeoutSeconds": 2,
                    "failureThreshold": 3,
                },
            }
        ],
    }
    if options.runtime_class:
        pod_spec["runtimeClassName"] = options.runtime_class
    if options.image_pull_secrets:
        pod_spec["imagePullSecrets"] = [{"name": secret} for secret in options.image_pull_secrets]
    if options.node_selector:
        pod_spec["nodeSelector"] = dict(options.node_selector)
    if options.tolerations:
        pod_spec["tolerations"] = [dict(toleration) for toleration in options.tolerations]
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": name,
            "namespace": options.namespace,
            "labels": dict(labels),
            "annotations": {ANNOTATION_LABELS: json.dumps(dict(docker_labels), sort_keys=True)},
        },
        "spec": pod_spec,
    }


def _ports(options: KubernetesOptions) -> dict[str, int]:
    return {"http": AGENT_SERVER_PORT, **({"live": LIVE_PORT} if options.live_gateway is not None else {})}


def build_service(
    name: str, namespace: str, labels: Mapping[str, str], owner: Mapping[str, Any], options: KubernetesOptions
) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {"name": name, "namespace": namespace, "labels": dict(labels), "ownerReferences": [dict(owner)]},
        "spec": {
            "type": "ClusterIP",
            "selector": {LABEL_SANDBOX: name},
            "ports": [
                {"name": name, "port": port, "targetPort": port, "protocol": "TCP"}
                for name, port in _ports(options).items()
            ],
        },
    }


# ------------------------------------------------------------------------------------------------------- pod status


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def docker_labels_of(pod: Mapping[str, Any]) -> dict[str, str]:
    """The Docker-style label map from the ``codefactory.labels`` annotation (empty when missing or invalid)."""
    annotations = cast(dict[str, str], (pod.get("metadata") or {}).get("annotations") or {})
    try:
        raw = json.loads(annotations.get(ANNOTATION_LABELS, "{}"))
    except ValueError:
        return {}
    if not isinstance(raw, dict):
        return {}
    return {str(key): str(value) for key, value in cast(dict[object, object], raw).items()}


def pod_status(pod: Mapping[str, Any]) -> str:
    """The Pod phase in lower case (``pending``, ``running``, ``succeeded``, ``failed``), or ``terminating``."""
    if (pod.get("metadata") or {}).get("deletionTimestamp"):
        return "terminating"
    return str((pod.get("status") or {}).get("phase") or "unknown").lower()


def pod_stopped_by(pod: Mapping[str, Any]) -> StoppedBy | None:
    """What ended the sandbox, None while it runs. Unlike on Docker, one command over the memory limit ends all of it:
    the kernel kills everything in the container, unless the kubelet is set to ``singleProcessOOMKill``."""
    status = cast(dict[str, Any], pod.get("status") or {})
    for container in cast(list[dict[str, Any]], status.get("containerStatuses") or []):
        ended = cast(dict[str, Any], (container.get("state") or {}).get("terminated") or {})
        if ended.get("reason") == "OOMKilled":
            return "memory"
    if status.get("phase") not in {"Failed", "Succeeded"} and not (pod.get("metadata") or {}).get("deletionTimestamp"):
        return None
    # "Pod ephemeral local storage usage exceeds the total limit of containers 300Mi." (or a container's, a volume's).
    # A node that runs out of disk evicts too ("The node was low on resource: ephemeral-storage"): not the task's doing.
    message = str(status.get("message") or "")
    over = status.get("reason") == "Evicted" and "exceed" in message and "node was low" not in message
    return "disk" if over else "other"


@dataclass(frozen=True)
class PodProgress:
    ready: bool = False
    fatal: str | None = None
    image_problem: bool = False
    note: str | None = None
    """Why it is still pending (unschedulable, pulling), for the timeout message."""


def pod_progress(pod: Mapping[str, Any]) -> PodProgress:
    """Read a Pod's status: ready, failed for good (and whether the image is the problem), or still starting."""
    status = cast(dict[str, Any], pod.get("status") or {})
    phase = status.get("phase")
    if (pod.get("metadata") or {}).get("deletionTimestamp"):
        return PodProgress(fatal="The sandbox pod is being deleted.")
    if phase in {"Failed", "Succeeded"}:
        reason = status.get("reason")
        suffix = f" ({reason})" if reason else ""
        return PodProgress(fatal=f"The sandbox stopped before the agent-server was ready{suffix}.")
    for container in cast(list[dict[str, Any]], status.get("containerStatuses") or []):
        state = cast(dict[str, Any], container.get("state") or {})
        waiting = cast(dict[str, Any] | None, state.get("waiting"))
        if waiting:
            reason = str(waiting.get("reason") or "")
            detail = redact_text(str(waiting.get("message") or reason))[:500]
            if reason in IMAGE_PULL_FAILURES:
                return PodProgress(fatal=detail, image_problem=True)
            if reason in FATAL_WAITING:
                return PodProgress(fatal=f"The sandbox container could not start ({reason}): {detail}")
            if reason:
                return PodProgress(note=f"container {reason}")
        if state.get("terminated"):
            code = cast(dict[str, Any], state["terminated"]).get("exitCode")
            return PodProgress(fatal=f"The sandbox stopped before the agent-server was ready (exit code {code}).")
    conditions = {
        str(condition.get("type")): condition
        for condition in cast(list[dict[str, Any]], status.get("conditions") or [])
    }
    if conditions.get("Ready", {}).get("status") == "True":
        return PodProgress(ready=True)
    scheduled = conditions.get("PodScheduled", {})
    if scheduled.get("status") == "False":
        message = redact_text(str(scheduled.get("message") or scheduled.get("reason") or "not scheduled"))[:500]
        return PodProgress(note=f"not scheduled: {message}")
    return PodProgress(note=f"phase {phase or 'unknown'}")


# ---------------------------------------------------------------------------------------------------------- provider


class KubernetesSandboxProvider:
    """``SandboxProvider`` on Kubernetes. Connects on first use; config problems surface as ``kubernetes_unavailable``.

    Also implements ``relabel`` (see ``codefactory.sandbox.warm_pool.SupportsRelabel``) so a warm pool can hand a
    pooled Pod to a task with the right owner labels.
    """

    name = PROVIDER_NAME

    def __init__(
        self,
        options: KubernetesOptions | None = None,
        *,
        config: KubeConfig | None = None,
        config_loader: Callable[[], KubeConfig] = load_kube_config,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Clock | None = None,
        probe: AsyncProbe = http_status,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """``transport`` replaces the network (tests pass an ``httpx.MockTransport``); ``config`` skips discovery."""
        self.options = options or KubernetesOptions()
        self._config = config
        self._config_loader = config_loader
        self._transport = transport
        self._clock: Clock = clock or SystemClock()
        self._probe = probe
        self._sleep = sleep
        self._client: httpx.AsyncClient | None = None
        self._client_lock = asyncio.Lock()
        self._background: set[asyncio.Task[None]] = set()

    @classmethod
    def from_settings(cls, settings: Settings, **changes: Any) -> KubernetesSandboxProvider:
        """Namespace and runtime class from ``CF_K8S_NAMESPACE`` / ``CF_K8S_RUNTIME_CLASS``; the egress proxy of
        ``deploy/k8s/optional/`` with ``CF_SANDBOX_NETWORK=allowlist``; the live gateway where live apps have an
        address; other options by name."""
        options = KubernetesOptions(
            namespace=settings.k8s_namespace,
            runtime_class=settings.k8s_runtime_class,
            egress_proxy=DEPLOYED_EGRESS_PROXY if settings.sandbox_network == "allowlist" else None,
            live_gateway=DEPLOYED_LIVE_GATEWAY if settings.live_off_reason() is None else None,
            live_max_s=settings.live_max_s,
        )
        option_names = set(KubernetesOptions.__dataclass_fields__)
        option_changes = {key: value for key, value in changes.items() if key in option_names}
        provider_kwargs = {key: value for key, value in changes.items() if key not in option_names}
        if option_changes:
            options = dataclasses.replace(options, **option_changes)
        return cls(options, **provider_kwargs)

    # ------------------------------------------------------------------------------------------------ plumbing

    @property
    def _ns(self) -> str:
        return self.options.namespace

    def _path(self, kind: str, name: str | None = None, *, sub: str | None = None) -> str:
        group = "/apis/networking.k8s.io/v1" if kind == "networkpolicies" else "/api/v1"
        path = f"{group}/namespaces/{self._ns}/{kind}"
        if name is not None:
            path += f"/{name}"
        if sub is not None:
            path += f"/{sub}"
        return path

    async def _http(self) -> httpx.AsyncClient:
        async with self._client_lock:
            if self._client is None:
                if self._config is None:
                    self._config = await asyncio.to_thread(self._config_loader)
                self._client = self._config.client(transport=self._transport)
            return self._client

    async def close(self) -> None:
        """Close the HTTP connection pool. The provider reconnects if used again."""
        async with self._client_lock:
            client, self._client = self._client, None
        if client is not None:
            await client.aclose()

    async def _send(
        self,
        method: str,
        path: str,
        *,
        body: Mapping[str, Any] | None = None,
        params: Mapping[str, str | int] | None = None,
        content_type: str = "application/json",
        code: str = "kubernetes_error",
        doing: str = "complete the request",
        missing_ok: bool = False,
    ) -> httpx.Response | None:
        """One API call. Every failure leaves as ``SandboxError``; 404 returns None when ``missing_ok``."""
        client = await self._http()
        headers = {"Content-Type": content_type} if body is not None else {}
        content = json.dumps(body).encode("utf-8") if body is not None else None
        try:
            response = await client.request(method, path, content=content, params=params, headers=headers)
        except httpx.TransportError as error:
            raise SandboxError(
                "kubernetes_unavailable",
                f"Lost the connection to the Kubernetes API while trying to {doing}. Check the cluster is reachable.",
                retryable=True,
            ) from error
        if response.status_code == 404 and missing_ok:
            return None
        if response.is_success:
            return response
        raise self._api_error(response, code=code, doing=doing)

    def _api_error(self, response: httpx.Response, *, code: str, doing: str) -> SandboxError:
        detail = redact_text(str(parse_object(response.content).get("message") or ""))[:500] or response.reason_phrase
        status = response.status_code
        if status in {401, 403}:
            message = (
                f"Kubernetes refused to {doing} (HTTP {status}): {detail}. Check the worker's service account and "
                f"its Role in namespace {self._ns} (deploy/k8s/rbac.yaml)."
            )
        else:
            message = f"Kubernetes could not {doing} (HTTP {status}): {detail}"
        return SandboxError(code, message, retryable=status == 429 or status >= 500)

    async def _json(self, method: str, path: str, **kwargs: Any) -> dict[str, Any] | None:
        response = await self._send(method, path, **kwargs)
        if response is None:
            return None
        found = parse_object(response.content)
        if not found:  # every answer is an object with a kind; this is the page of something in between
            raise SandboxError("kubernetes_error", "The Kubernetes API sent an unexpected answer.", retryable=True)
        return found

    async def _get_managed_pod(self, sandbox_id: str, *, doing: str, code: str) -> dict[str, Any] | None:
        """The Pod if it exists and is a Code Factory sandbox. Never touches other Pods."""
        if not is_sandbox_name(sandbox_id):
            return None
        pod = await self._json("GET", self._path("pods", sandbox_id), code=code, doing=doing, missing_ok=True)
        if pod is None:
            return None
        if ((pod.get("metadata") or {}).get("labels") or {}).get(LABEL_MANAGED) != "true":
            return None
        return pod

    def _url(self, name: str) -> str:
        return self.options.service_url.format(name=name, namespace=self._ns, port=AGENT_SERVER_PORT)

    # ------------------------------------------------------------------------------------------------ provider

    async def create(self, spec: SandboxSpec, *, owner: str, task_id: str) -> SandboxHandle:
        session_key = secrets.token_urlsafe(32)
        created_at = self._clock.now()
        expires_at = created_at + timedelta(seconds=spec.ttl_seconds)
        name = sandbox_name(task_id)
        docker_labels = build_labels(spec, owner=owner, task_id=task_id, created_at=created_at, expires_at=expires_at)
        labels = kube_labels(name, docker_labels)
        # Built first so an unsupported policy fails before anything exists.
        policy = build_network_policy(name, self._ns, labels, spec.network, self.options)
        pod = build_pod(spec, name=name, labels=labels, docker_labels=docker_labels, options=self.options)
        secret = build_secret(name, self._ns, labels, session_key)

        try:
            await self._create_objects(name, labels, policy=policy, secret=secret, pod=pod)
        except BaseException:
            cleanup = asyncio.ensure_future(self._delete_objects(name))
            self._background.add(cleanup)
            cleanup.add_done_callback(self._background.discard)
            with contextlib.suppress(Exception):
                await asyncio.shield(cleanup)
            raise
        url = self._url(name)
        log.info("sandbox_created", sandbox_id=name, url=url, image=spec.image, namespace=self._ns)
        return SandboxHandle(
            id=name,
            provider=PROVIDER_NAME,
            url=url,
            session_key=SecretStr(session_key),
            created_at=created_at,
            expires_at=expires_at,
        )

    async def _create_objects(
        self,
        name: str,
        labels: Mapping[str, str],
        *,
        policy: Mapping[str, Any],
        secret: Mapping[str, Any],
        pod: Mapping[str, Any],
    ) -> None:
        code = "sandbox_create_failed"
        doing = "create the sandbox's network policy"
        await self._send("POST", self._path("networkpolicies"), body=policy, code=code, doing=doing)
        await self._send("POST", self._path("secrets"), body=secret, code=code, doing="create the sandbox's secret")
        created = await self._send("POST", self._path("pods"), body=pod, code=code, doing="create the sandbox pod")
        uid = str((parse_object(cast(httpx.Response, created).content).get("metadata") or {}).get("uid") or "")
        if not uid:
            raise SandboxError(code, "Kubernetes created the sandbox pod but returned no uid.")
        owner = owner_reference(name, uid)
        service = build_service(name, self._ns, labels, owner, self.options)
        await self._send("POST", self._path("services"), body=service, code=code, doing="create the sandbox service")
        patch = {"metadata": {"ownerReferences": [owner]}}
        for kind in ("secrets", "networkpolicies"):
            await self._send(
                "PATCH",
                self._path(kind, name),
                body=patch,
                content_type="application/merge-patch+json",
                code=code,
                doing="link the sandbox's objects to its pod",
            )

    async def _delete_objects(self, name: str) -> None:
        """Delete the Pod and its Secret, Service and NetworkPolicy. Missing objects are fine."""
        code = "sandbox_destroy_failed"
        pod_options = {
            "apiVersion": "v1",
            "kind": "DeleteOptions",
            "propagationPolicy": "Background",
            "gracePeriodSeconds": 5,
        }
        doing = "delete the sandbox pod"
        await self._send("DELETE", self._path("pods", name), body=pod_options, code=code, doing=doing, missing_ok=True)
        for kind in ("services", "secrets", "networkpolicies"):
            await self._send(
                "DELETE", self._path(kind, name), code=code, doing=f"delete the sandbox's {kind[:-1]}", missing_ok=True
            )

    async def wait_ready(self, handle: SandboxHandle, *, timeout_s: float = 120) -> None:
        deadline = self._clock.monotonic() + timeout_s
        delay = 0.5
        while True:
            pod = await self._get_managed_pod(handle.id, doing="read the sandbox pod", code="kubernetes_error")
            if pod is None:
                await self._fail_not_ready(handle, "The sandbox pod is gone.")
            progress = pod_progress(pod)
            if progress.image_problem:
                image = str(((pod.get("spec") or {}).get("containers") or [{}])[0].get("image", ""))
                await self._destroy_quietly(handle.id)
                raise SandboxError(
                    "image_not_found",
                    f"The cluster could not pull the sandbox image {image}: {progress.fatal}. Push it to a registry "
                    "the cluster can reach and set CF_SANDBOX_IMAGE.",
                )
            if progress.fatal:
                await self._fail_not_ready(handle, progress.fatal)
            if progress.ready:
                break
            if self._clock.monotonic() >= deadline:
                note = f" Last state: {progress.note}." if progress.note else ""
                await self._fail_not_ready(handle, f"The agent-server was not ready after {timeout_s:.0f}s.{note}")
            await self._sleep(delay)
            delay = min(delay * 2, 2.0)
        if await self._probe(f"{handle.url}/server_info") != 200:
            await self._fail_not_ready(handle, "The agent-server is up but /server_info does not answer.")
        log.info("sandbox_ready", sandbox_id=handle.id)

    async def _destroy_quietly(self, sandbox_id: str) -> None:
        try:
            await self.destroy(sandbox_id)
        except SandboxError:
            log.warning("sandbox_destroy_failed", sandbox_id=sandbox_id)

    async def _fail_not_ready(self, handle: SandboxHandle, reason: str) -> NoReturn:
        try:
            tail = await self.logs(handle.id, tail=READY_LOG_LINES)
        except SandboxError:
            tail = ""
        tail = tail.replace(handle.session_key.get_secret_value(), "[REDACTED]")
        await self._destroy_quietly(handle.id)
        message = reason if not tail.strip() else f"{reason} Last log lines:\n{tail.rstrip()}"
        raise SandboxError("sandbox_not_ready", message)

    async def destroy(self, sandbox_id: str) -> None:
        if not is_sandbox_name(sandbox_id):
            return  # not a name this provider makes: nothing of ours to remove
        path = self._path("pods", sandbox_id)
        pod = await self._json(
            "GET", path, code="sandbox_destroy_failed", doing="read the sandbox pod", missing_ok=True
        )
        if pod is not None and ((pod.get("metadata") or {}).get("labels") or {}).get(LABEL_MANAGED) != "true":
            log.warning("sandbox_destroy_skipped_unmanaged", sandbox_id=sandbox_id)
            return
        await self._delete_objects(sandbox_id)
        log.info("sandbox_destroyed", sandbox_id=sandbox_id)

    async def list(self, *, owner: str | None = None) -> list[SandboxInfo]:
        selector = f"{LABEL_MANAGED}=true"
        if owner is not None:
            selector += f",{LABEL_OWNER}={label_value(owner)}"
        params = {"labelSelector": selector}
        body = await self._json("GET", self._path("pods"), params=params, doing="list sandboxes") or {}
        infos = [self._info(pod) for pod in cast(list[dict[str, Any]], body.get("items") or [])]
        if owner is not None:
            infos = [info for info in infos if info.owner == owner]
        return sorted(infos, key=lambda info: (info.created_at is None, info.created_at or self._clock.now(), info.id))

    def _info(self, pod: Mapping[str, Any]) -> SandboxInfo:
        metadata = cast(dict[str, Any], pod.get("metadata") or {})
        labels = docker_labels_of(pod)
        status = pod_status(pod)
        name = str(metadata.get("name", ""))
        containers = cast(list[dict[str, Any]], (pod.get("spec") or {}).get("containers") or [{}])
        return SandboxInfo(
            id=name,
            provider=PROVIDER_NAME,
            status=status,
            image=str(containers[0].get("image") or ""),
            owner=labels.get(LABEL_OWNER),
            task_id=labels.get(LABEL_TASK_ID),
            url=self._url(name) if status == "running" else None,
            created_at=_parse_time(labels.get(LABEL_CREATED_AT)),
            expires_at=_parse_time(labels.get(LABEL_EXPIRES_AT)),
            labels=labels,
        )

    async def live_url(self, sandbox_id: str) -> str | None:
        """The live port on the sandbox's Service, which its NetworkPolicy opens to the live gateway only; None when
        apps are not shared here (``KubernetesOptions.live_gateway``) or the sandbox is gone."""
        if self.options.live_gateway is None:
            return None
        pod = await self._get_managed_pod(sandbox_id, doing="read the sandbox pod", code="sandbox_inspect_failed")
        if pod is None:
            return None
        return self.options.service_url.format(name=sandbox_id, namespace=self._ns, port=LIVE_PORT)

    async def disk_used(self, sandbox_id: str, *, with_cache: bool = True) -> DiskUse | None:
        """None: the kubelet evicts a pod over its ephemeral-storage limit (``SandboxSpec.disk_mb``, ``stopped_by``)."""
        return None

    async def stopped_by(self, sandbox_id: str) -> StoppedBy | None:
        pod = await self._get_managed_pod(sandbox_id, doing="read the sandbox pod", code="sandbox_inspect_failed")
        return "gone" if pod is None else pod_stopped_by(pod)

    async def drop_cache(self, volume: str) -> bool:
        """False: sandboxes have no package cache on Kubernetes."""
        return False

    async def drop_old_caches(self) -> builtins.list[str]:
        return []

    async def logs(self, sandbox_id: str, *, tail: int = 200) -> str:
        pod = await self._get_managed_pod(sandbox_id, doing="read the sandbox pod", code="sandbox_logs_failed")
        if pod is None:
            raise SandboxError("sandbox_not_found", "That sandbox does not exist (any more).")
        client = await self._http()
        try:
            response = await client.get(
                self._path("pods", sandbox_id, sub="log"), params={"container": CONTAINER_NAME, "tailLines": tail}
            )
        except httpx.TransportError as error:
            raise SandboxError(
                "kubernetes_unavailable",
                "Lost the connection to the Kubernetes API while reading logs.",
                retryable=True,
            ) from error
        if response.status_code == 400:
            return ""  # the container has not started yet: no logs, as Docker answers for a created container
        if response.status_code == 404:
            raise SandboxError("sandbox_not_found", "That sandbox does not exist (any more).")
        if not response.is_success:
            raise self._api_error(response, code="sandbox_logs_failed", doing="read the sandbox's logs")
        return redact_text(response.text)

    # ------------------------------------------------------------------------------------------------ warm pool

    async def relabel(
        self, sandbox_id: str, *, owner: str, task_id: str, expires_at: datetime, labels: Mapping[str, str]
    ) -> None:
        """Hand a (pooled) sandbox to another owner and task: rewrite its labels and annotation in one patch."""
        pod = await self._get_managed_pod(sandbox_id, doing="read the sandbox pod", code="sandbox_relabel_failed")
        if pod is None:
            raise SandboxError("sandbox_not_found", "That sandbox does not exist (any more).")
        current = docker_labels_of(pod)
        created_at = _parse_time(current.get(LABEL_CREATED_AT)) or self._clock.now()
        new_docker = {
            **labels,
            LABEL_MANAGED: "true",
            LABEL_OWNER: owner,
            LABEL_TASK_ID: task_id,
            LABEL_CREATED_AT: created_at.isoformat(),
            LABEL_EXPIRES_AT: expires_at.isoformat(),
        }
        old_kube = cast(dict[str, str], (pod.get("metadata") or {}).get("labels") or {})
        new_kube = kube_labels(sandbox_id, new_docker)
        merged: dict[str, str | None] = {key: None for key in old_kube if key not in new_kube}  # remove stale labels
        merged.update(new_kube)
        patch = {
            "metadata": {
                "labels": merged,
                "annotations": {ANNOTATION_LABELS: json.dumps(new_docker, sort_keys=True)},
            }
        }
        await self._send(
            "PATCH",
            self._path("pods", sandbox_id),
            body=patch,
            content_type="application/merge-patch+json",
            code="sandbox_relabel_failed",
            doing="relabel the sandbox pod",
        )
