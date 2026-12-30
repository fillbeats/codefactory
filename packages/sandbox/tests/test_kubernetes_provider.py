"""KubernetesSandboxProvider against a fake API server (httpx.MockTransport): no cluster needed."""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from codefactory.contracts import SandboxSpec
from codefactory.core import SandboxError, Settings
from codefactory.core.testing import FakeClock
from codefactory.sandbox import LABEL_EXPIRES_AT, LABEL_MANAGED, LABEL_OWNER, LABEL_TASK_ID, SandboxProvider
from codefactory.sandbox.docker_provider import session_key_hash
from codefactory.sandbox.firewall import BLOCKED_V4
from codefactory.sandbox.kubernetes import (
    ANNOTATION_LABELS,
    LABEL_SANDBOX,
    EgressProxy,
    KubernetesOptions,
    KubernetesSandboxProvider,
    PeerSelector,
    is_sandbox_name,
    label_value,
    pod_progress,
    sandbox_name,
)
from codefactory.sandbox.kubernetes_config import KubeConfig

from .fake_kube import FakeKube

START = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)
TOKEN = "fake-test-token-not-a-secret"  # noqa: S105 - test value
PROXY = EgressProxy(
    url="http://codefactory-egress-proxy.codefactory.svc:3128",
    pods=PeerSelector("codefactory", {"app.kubernetes.io/name": "codefactory-egress-proxy"}),
)


class Probe:
    def __init__(self, status: int | None = 200) -> None:
        self.status = status
        self.urls: list[str] = []

    async def __call__(self, url: str) -> int | None:
        self.urls.append(url)
        return self.status


def make(
    options: KubernetesOptions | None = None,
    *,
    kube: FakeKube | None = None,
    probe: Probe | None = None,
    on_sleep: Callable[[int], None] | None = None,
) -> tuple[KubernetesSandboxProvider, FakeKube, FakeClock]:
    kube = kube or FakeKube()
    clock = FakeClock(START)
    sleeps = 0

    async def sleep(seconds: float) -> None:
        nonlocal sleeps
        sleeps += 1
        clock.advance(seconds)
        if on_sleep is not None:
            on_sleep(sleeps)

    provider = KubernetesSandboxProvider(
        options,
        config=KubeConfig(server="https://kube.test:6443", token=SecretStr(TOKEN)),
        transport=kube.transport(),
        clock=clock,
        probe=probe or Probe(),
        sleep=sleep,
    )
    return provider, kube, clock


def spec(**changes: object) -> SandboxSpec:
    return SandboxSpec.model_validate({"image": "registry.example.com/codefactory-sandbox:1.73.1", **changes})


def test_providers_satisfy_the_protocol() -> None:
    provider: SandboxProvider = make()[0]
    assert provider.name == "kubernetes"


# ------------------------------------------------------------------------------------------------------------ naming


def test_sandbox_names_are_valid_dns_labels() -> None:
    for task_id in ["task-1", "TASK_With.Odd/Chars!", "x" * 200, "---", "01J9ZK3Y"]:
        name = sandbox_name(task_id)
        assert is_sandbox_name(name), name
        assert len(name) <= 63
    assert not is_sandbox_name("kube-dns")
    assert not is_sandbox_name("cf-" + "a" * 70)


def test_label_value_keeps_valid_values_and_hashes_others() -> None:
    assert label_value("user_123") == "user_123"
    hashed = label_value("alice@example.com")
    assert hashed.startswith("h-") and len(hashed) <= 63
    assert label_value("alice@example.com") == hashed
    assert label_value("2026-12-20T10:00:00+00:00").startswith("h-")


# ------------------------------------------------------------------------------------------------------------ create


async def test_create_sends_the_four_objects_in_a_safe_order() -> None:
    provider, kube, _ = make()
    handle = await provider.create(spec(ttl_seconds=600), owner="alice", task_id="task-1")

    order = [(call.method, call.kind) for call in kube.calls]
    assert order == [
        ("POST", "networkpolicies"),
        ("POST", "secrets"),
        ("POST", "pods"),
        ("POST", "services"),
        ("PATCH", "secrets"),
        ("PATCH", "networkpolicies"),
    ]
    assert all(call.authorization == f"Bearer {TOKEN}" for call in kube.calls)
    name = handle.id
    assert handle.provider == "kubernetes"
    assert handle.url == f"http://{name}.codefactory-sandboxes.svc:8000"
    assert handle.created_at == START
    assert handle.expires_at == START + timedelta(seconds=600)
    for kind in ("pods", "secrets", "services", "networkpolicies"):
        assert kube.names(kind) == [name]


async def test_pod_is_hardened() -> None:
    provider, kube, _ = make(KubernetesOptions(runtime_class="gvisor"))
    handle = await provider.create(spec(cpus=1.5, memory_mb=2048, ttl_seconds=900), owner="alice", task_id="t1")
    pod = kube.requests_of("POST", "pods")[0].body
    assert pod is not None
    pod_spec = pod["spec"]
    assert pod_spec["runtimeClassName"] == "gvisor"
    assert pod_spec["restartPolicy"] == "Never"
    assert pod_spec["automountServiceAccountToken"] is False
    assert pod_spec["enableServiceLinks"] is False
    assert pod_spec["hostNetwork"] is pod_spec["hostPID"] is pod_spec["hostIPC"] is False
    assert pod_spec["activeDeadlineSeconds"] == 900 + 600
    assert pod_spec["securityContext"] == {
        "runAsNonRoot": True,
        "runAsUser": 10001,
        "runAsGroup": 10001,
        "fsGroup": 10001,
        "seccompProfile": {"type": "RuntimeDefault"},
    }
    (container,) = pod_spec["containers"]
    assert container["image"] == "registry.example.com/codefactory-sandbox:1.73.1"
    assert container["securityContext"] == {
        "allowPrivilegeEscalation": False,
        "privileged": False,
        "runAsNonRoot": True,
        "capabilities": {"drop": ["ALL"]},
        "seccompProfile": {"type": "RuntimeDefault"},
    }
    assert container["resources"] == {
        "limits": {"cpu": "1500m", "memory": "2048Mi", "ephemeral-storage": "20480Mi"},
        "requests": {"cpu": "750m", "memory": "2048Mi", "ephemeral-storage": "20480Mi"},
    }
    assert container["ports"] == [{"name": "http", "containerPort": 8000, "protocol": "TCP"}]
    assert container["readinessProbe"]["httpGet"] == {"path": "/ready", "port": 8000}
    assert "volumes" not in pod_spec  # no host mounts, nothing mounted at all
    assert pod["metadata"]["namespace"] == "codefactory-sandboxes"
    assert pod["metadata"]["name"] == handle.id


async def test_session_key_lives_only_in_the_secret() -> None:
    provider, kube, _ = make()
    handle = await provider.create(
        spec(env={"SESSION_API_KEY": "attacker-chosen", "FOO": "bar"}), owner="a", task_id="t"
    )
    key = handle.session_key.get_secret_value()

    secret = kube.requests_of("POST", "secrets")[0].body
    assert secret is not None
    # Only the key's hash is stored and given to the pod (harness eval F2).
    assert base64.b64decode(secret["data"]["OH_SESSION_API_KEY_HASHES_0"]).decode() == session_key_hash(key)
    assert key not in json.dumps(secret)
    pod = kube.requests_of("POST", "pods")[0].body
    assert key not in json.dumps(pod)
    env = pod["spec"]["containers"][0]["env"] if pod else []
    assert {"name": "FOO", "value": "bar"} in env
    assert {"name": "OH_ENABLE_VSCODE", "value": "false"} in env
    assert not [item for item in env if item["name"] == "SESSION_API_KEY"]
    session_entries = [item for item in env if item["name"] == "OH_SESSION_API_KEY_HASHES_0"]
    assert session_entries == [
        {
            "name": "OH_SESSION_API_KEY_HASHES_0",
            "valueFrom": {"secretKeyRef": {"name": handle.id, "key": "OH_SESSION_API_KEY_HASHES_0"}},
        }
    ]
    for call in kube.calls:
        assert key not in json.dumps(call.body)


async def test_labels_mirror_docker_and_annotation_keeps_exact_values() -> None:
    provider, kube, _ = make()
    handle = await provider.create(
        spec(labels={"codefactory.profile": "default", "bad key!": "x", LABEL_OWNER: "spoofed"}),
        owner="alice@example.com",
        task_id="task-1",
    )
    pod = kube.get("pods", handle.id)
    assert pod is not None
    labels = pod["metadata"]["labels"]
    assert labels[LABEL_MANAGED] == "true"
    assert labels[LABEL_OWNER] == label_value("alice@example.com")
    assert labels[LABEL_TASK_ID] == "task-1"
    assert labels[LABEL_SANDBOX] == handle.id
    assert labels["codefactory.profile"] == "default"
    assert "bad key!" not in labels
    exact = json.loads(pod["metadata"]["annotations"][ANNOTATION_LABELS])
    assert exact[LABEL_OWNER] == "alice@example.com"  # ours win over the spec's
    assert exact[LABEL_EXPIRES_AT] == handle.expires_at.isoformat()
    assert exact["bad key!"] == "x"
    for kind in ("secrets", "services", "networkpolicies"):
        obj = kube.get(kind, handle.id)
        assert obj is not None and obj["metadata"]["labels"][LABEL_SANDBOX] == handle.id


async def test_dependents_are_owned_by_the_pod_and_collected_with_it() -> None:
    provider, kube, _ = make()
    handle = await provider.create(spec(), owner="alice", task_id="task-1")
    pod = kube.get("pods", handle.id)
    assert pod is not None
    uid = pod["metadata"]["uid"]
    for kind in ("secrets", "services", "networkpolicies"):
        obj = kube.get(kind, handle.id)
        assert obj is not None
        assert obj["metadata"]["ownerReferences"] == [
            {"apiVersion": "v1", "kind": "Pod", "name": handle.id, "uid": uid}
        ]
    service = kube.get("services", handle.id)
    assert service is not None
    assert service["spec"] == {
        "type": "ClusterIP",
        "selector": {LABEL_SANDBOX: handle.id},
        "ports": [{"name": "http", "port": 8000, "targetPort": 8000, "protocol": "TCP"}],
    }
    # Deleting only the Pod (e.g. kubectl delete pod) garbage-collects the rest.
    kube.handle(httpx.Request("DELETE", f"https://kube.test/api/v1/namespaces/codefactory-sandboxes/pods/{handle.id}"))
    assert kube.objects == {}


async def test_open_network_policy_blocks_private_ranges_and_allows_only_workers_in() -> None:
    provider, kube, _ = make()
    handle = await provider.create(spec(), owner="alice", task_id="task-1")
    policy = kube.requests_of("POST", "networkpolicies")[0].body
    assert policy is not None
    assert policy["apiVersion"] == "networking.k8s.io/v1"
    body = policy["spec"]
    assert body["podSelector"] == {"matchLabels": {LABEL_SANDBOX: handle.id}}
    assert body["policyTypes"] == ["Ingress", "Egress"]
    worker_peer = {
        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "codefactory"}},
        "podSelector": {"matchLabels": {"app.kubernetes.io/name": "codefactory-worker"}},
    }
    assert body["ingress"] == [{"from": [worker_peer], "ports": [{"protocol": "TCP", "port": 8000}]}]
    dns, model_proxy, internet = body["egress"]
    assert dns["ports"] == [{"protocol": "UDP", "port": 53}, {"protocol": "TCP", "port": 53}]
    assert model_proxy == {"to": [worker_peer], "ports": [{"protocol": "TCP", "port": 8790}]}
    v4, v6 = internet["to"]
    assert v4["ipBlock"]["cidr"] == "0.0.0.0/0"
    assert {"10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16"} <= set(v4["ipBlock"]["except"])
    assert v6["ipBlock"]["cidr"] == "::/0"
    pod = kube.get("pods", handle.id)
    assert pod is not None
    names = {item["name"] for item in pod["spec"]["containers"][0]["env"]}
    assert "HTTPS_PROXY" not in names


async def test_open_network_policy_blocks_what_a_docker_sandbox_cannot_reach_and_the_operators_own() -> None:
    provider, kube, _ = make()
    network = {"mode": "open", "block": ["203.0.113.7", "198.51.100.0/24", "2001:db8::/32", "10.0.0.0/8"]}
    await provider.create(spec(network=network), owner="alice", task_id="task-1")
    policy = kube.requests_of("POST", "networkpolicies")[0].body
    assert policy is not None
    v4, v6 = (peer["ipBlock"]["except"] for peer in policy["spec"]["egress"][2]["to"])
    assert v4 == [*BLOCKED_V4, "203.0.113.7/32", "198.51.100.0/24"]
    assert "192.0.0.0/24" in v4 and "168.63.129.16/32" in v4, "Oracle's and Azure's metadata services"
    assert "64:ff9b::/96" in v6 and "2001:db8::/32" in v6
    assert not any(net.startswith("::ffff") for net in v6), "Kubernetes refuses IPv4 addresses written as IPv6"
    for cidr, nets in (("0.0.0.0/0", v4), ("::/0", v6)):  # the API refuses an except outside its cidr
        assert all(ipaddress.ip_network(n).version == ipaddress.ip_network(cidr).version for n in nets)


async def test_a_block_that_is_no_address_stops_the_sandbox() -> None:
    provider, kube, _ = make()
    with pytest.raises(SandboxError) as caught:
        await provider.create(spec(network={"mode": "open", "block": ["my-server"]}), owner="a", task_id="t")
    assert caught.value.code == "sandbox_block_invalid"
    assert kube.requests_of("POST", "pods") == []


async def test_allowlist_policy_allows_only_dns_model_proxy_and_egress_proxy() -> None:
    provider, kube, _ = make(KubernetesOptions(egress_proxy=PROXY))
    handle = await provider.create(
        spec(network={"mode": "allowlist", "allow": ["github.com"]}), owner="alice", task_id="task-1"
    )
    policy = kube.get("networkpolicies", handle.id)
    assert policy is not None
    egress = policy["spec"]["egress"]
    assert len(egress) == 3
    assert egress[2] == {"to": [PROXY.pods.peer()], "ports": [{"protocol": "TCP", "port": 3128}]}
    assert not any("ipBlock" in peer for rule in egress for peer in rule["to"])
    pod = kube.get("pods", handle.id)
    assert pod is not None
    env = {item["name"]: item.get("value") for item in pod["spec"]["containers"][0]["env"]}
    assert env["HTTPS_PROXY"] == env["HTTP_PROXY"] == env["https_proxy"] == PROXY.url
    assert ".svc" in env["NO_PROXY"]


async def test_allowlist_without_egress_proxy_fails_before_creating_anything() -> None:
    provider, kube, _ = make()
    with pytest.raises(SandboxError) as caught:
        await provider.create(spec(network={"mode": "allowlist", "allow": ["github.com"]}), owner="a", task_id="t")
    assert caught.value.code == "network_policy_unsupported"
    assert kube.calls == []


async def test_failed_create_removes_what_was_made_and_reports_permissions() -> None:
    kube = FakeKube(fail={("POST", "pods"): (403, 'pods is forbidden: User "system:serviceaccount:x" cannot create')})
    provider, _, _ = make(kube=kube)
    with pytest.raises(SandboxError) as caught:
        await provider.create(spec(), owner="alice", task_id="task-1")
    assert caught.value.code == "sandbox_create_failed"
    assert "HTTP 403" in caught.value.message
    assert "rbac.yaml" in caught.value.message
    assert not caught.value.retryable
    assert kube.objects == {}  # the Secret and NetworkPolicy made before the Pod are gone


@pytest.mark.parametrize("status", [200, 201, 302, 403, 404, 409, 500, 502])
@pytest.mark.parametrize("body", [b"", b"<html>gateway</html>", b"null", b"[]", b'{"message": [5]}', b"[" * 100_000])
async def test_whatever_the_api_server_answers_is_an_error_of_ours(status: int, body: bytes) -> None:
    """The page of a load balancer in front of the API server was a ``JSONDecodeError``, which nobody expected."""
    provider = KubernetesSandboxProvider(
        config=KubeConfig(server="https://kube.test:6443", token=SecretStr(TOKEN)),
        transport=httpx.MockTransport(lambda _r: httpx.Response(status, content=body)),
        clock=FakeClock(START),
        probe=Probe(),
    )
    name = sandbox_name("task-1")
    requests: list[Callable[[], Awaitable[Any]]] = [
        lambda: provider.create(spec(), owner="alice", task_id="task-1"),
        lambda: provider.destroy(name),
        lambda: provider.list(),
        lambda: provider.live_url(name),
        lambda: provider.logs(name),
        lambda: provider.relabel(name, owner="bob", task_id="t2", expires_at=START, labels={}),
    ]
    for ask in requests:
        try:
            await ask()
        except SandboxError as error:
            assert TOKEN not in error.message and "[[" not in error.message


async def test_server_errors_are_retryable() -> None:
    kube = FakeKube(fail={("POST", "services"): (503, "etcd leader changed")})
    provider, _, _ = make(kube=kube)
    with pytest.raises(SandboxError) as caught:
        await provider.create(spec(), owner="alice", task_id="task-1")
    assert caught.value.retryable
    assert kube.objects == {}


async def test_unreachable_api_is_kubernetes_unavailable() -> None:
    kube = FakeKube(transport_errors={("POST", "networkpolicies")})
    provider, _, _ = make(kube=kube)
    with pytest.raises(SandboxError) as caught:
        await provider.create(spec(), owner="alice", task_id="task-1")
    assert caught.value.code == "kubernetes_unavailable"
    assert caught.value.retryable


async def test_missing_config_surfaces_on_first_use() -> None:
    def no_config() -> KubeConfig:
        raise SandboxError("kubernetes_unavailable", "No Kubernetes configuration")

    provider = KubernetesSandboxProvider(config_loader=no_config)
    with pytest.raises(SandboxError) as caught:
        await provider.list()
    assert caught.value.code == "kubernetes_unavailable"


async def test_cancelled_create_cleans_up() -> None:
    kube = FakeKube()
    entered = asyncio.Event()
    release = asyncio.Event()
    inner = kube.transport()

    class SlowTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if request.method == "POST" and request.url.path.endswith("/services"):
                entered.set()
                await release.wait()
            return await inner.handle_async_request(request)

    provider = KubernetesSandboxProvider(
        config=KubeConfig(server="https://kube.test", token=SecretStr(TOKEN)), transport=SlowTransport()
    )
    task = asyncio.create_task(provider.create(spec(), owner="alice", task_id="task-1"))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert kube.objects == {}


# -------------------------------------------------------------------------------------------------------- wait_ready


async def test_wait_ready_polls_until_ready_then_checks_server_info() -> None:
    probe = Probe()
    holder: dict[str, str] = {}

    def on_sleep(count: int) -> None:
        if count == 2:
            kube.mark_ready(holder["name"])

    provider, kube, _ = make(probe=probe, on_sleep=on_sleep)
    handle = await provider.create(spec(), owner="alice", task_id="task-1")
    holder["name"] = handle.id
    await provider.wait_ready(handle)
    assert probe.urls == [f"{handle.url}/server_info"]
    assert kube.names("pods") == [handle.id]


async def test_wait_ready_image_pull_failure_is_image_not_found_and_destroys() -> None:
    provider, kube, _ = make()
    handle = await provider.create(spec(), owner="alice", task_id="task-1")
    kube.set_pod_status(
        handle.id,
        {
            "phase": "Pending",
            "containerStatuses": [
                {
                    "name": "agent-server",
                    "state": {"waiting": {"reason": "ImagePullBackOff", "message": "Back-off pulling image"}},
                }
            ],
        },
    )
    with pytest.raises(SandboxError) as caught:
        await provider.wait_ready(handle)
    assert caught.value.code == "image_not_found"
    assert "registry.example.com/codefactory-sandbox:1.73.1" in caught.value.message
    assert kube.objects == {}


async def test_wait_ready_timeout_includes_redacted_logs_and_destroys() -> None:
    provider, kube, _ = make()
    handle = await provider.create(spec(), owner="alice", task_id="task-1")
    key = handle.session_key.get_secret_value()
    kube.logs[handle.id] = f"starting\nkey is {key}\nAuthorization: Bearer abcdefghijklmnopqrstuvwxyz0123\n"
    kube.set_pod_status(
        handle.id,
        {
            "phase": "Pending",
            "conditions": [
                {"type": "PodScheduled", "status": "False", "reason": "Unschedulable", "message": "0/3 nodes: cpu"}
            ],
        },
    )
    with pytest.raises(SandboxError) as caught:
        await provider.wait_ready(handle, timeout_s=10)
    message = caught.value.message
    assert caught.value.code == "sandbox_not_ready"
    assert "not ready after 10s" in message
    assert "0/3 nodes" in message
    assert "starting" in message
    assert key not in message
    assert "abcdefghijklmnopqrstuvwxyz0123" not in message
    assert kube.objects == {}


EVICTED = {
    "phase": "Failed",
    "reason": "Evicted",
    "containerStatuses": [{"state": {"terminated": {"reason": "Error"}}}],
}


@pytest.mark.parametrize(
    ("status", "by"),
    [  # as a real cluster (v1.37) writes them
        ({"phase": "Running", "containerStatuses": [{"state": {"running": {}}}]}, None),
        ({"phase": "Pending"}, None),
        ({"phase": "Failed", "containerStatuses": [{"state": {"terminated": {"reason": "OOMKilled"}}}]}, "memory"),
        (
            {**EVICTED, "message": "Pod ephemeral local storage usage exceeds the total limit of containers 300Mi. "},
            "disk",
        ),
        ({**EVICTED, "message": 'Container agent-server exceeded its local ephemeral storage limit "300Mi". '}, "disk"),
        ({**EVICTED, "message": 'Usage of EmptyDir volume "tmp" exceeds the limit "1Gi". '}, "disk"),
        (
            {
                **EVICTED,
                "message": "The node was low on resource: ephemeral-storage. Container agent-server was using 9Gi, "
                "which exceeds its request of 1Gi. ",
            },
            "other",
        ),
        ({**EVICTED, "message": "The node was low on resource: memory. "}, "other"),
        (
            {"phase": "Failed", "reason": "Terminated", "message": "Pod was terminated in response to node shutdown."},
            "other",
        ),
        ({"phase": "Succeeded"}, "other"),
    ],
)
async def test_what_ended_a_sandbox(status: dict[str, Any], by: str | None) -> None:
    provider, kube, _ = make()
    handle = await provider.create(spec(), owner="alice", task_id="task-1")
    kube.set_pod_status(handle.id, status)
    assert await provider.stopped_by(handle.id) == by


async def test_a_sandbox_that_is_gone_or_not_ours_is_gone() -> None:
    provider, _, _ = make()
    handle = await provider.create(spec(), owner="alice", task_id="task-1")
    await provider.destroy(handle.id)
    assert await provider.stopped_by(handle.id) == "gone"
    assert await provider.stopped_by("../nodes/x") == "gone"


async def test_wait_ready_fails_fast_when_the_container_exits() -> None:
    provider, kube, clock = make()
    handle = await provider.create(spec(), owner="alice", task_id="task-1")
    kube.set_pod_status(
        handle.id,
        {"phase": "Failed", "containerStatuses": [{"name": "agent-server", "state": {"terminated": {"exitCode": 1}}}]},
    )
    with pytest.raises(SandboxError) as caught:
        await provider.wait_ready(handle, timeout_s=120)
    assert caught.value.code == "sandbox_not_ready"
    assert clock.monotonic() == 0  # no waiting
    assert kube.objects == {}


async def test_wait_ready_requires_server_info() -> None:
    provider, kube, _ = make(probe=Probe(status=None))
    handle = await provider.create(spec(), owner="alice", task_id="task-1")
    kube.mark_ready(handle.id)
    with pytest.raises(SandboxError) as caught:
        await provider.wait_ready(handle)
    assert "/server_info" in caught.value.message
    assert kube.objects == {}


async def test_wait_ready_on_a_vanished_pod() -> None:
    provider, kube, _ = make()
    handle = await provider.create(spec(), owner="alice", task_id="task-1")
    kube.objects.clear()
    with pytest.raises(SandboxError) as caught:
        await provider.wait_ready(handle)
    assert caught.value.code == "sandbox_not_ready"


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ({"phase": "Pending", "containerStatuses": [{"state": {"waiting": {"reason": "ContainerCreating"}}}]}, "note"),
        ({"phase": "Pending", "containerStatuses": [{"state": {"waiting": {"reason": "ErrImagePull"}}}]}, "note"),
        ({"phase": "Pending", "containerStatuses": [{"state": {"waiting": {"reason": "InvalidImageName"}}}]}, "image"),
        ({"phase": "Running", "containerStatuses": [{"state": {"waiting": {"reason": "CrashLoopBackOff"}}}]}, "fatal"),
        ({"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]}, "ready"),
        ({"phase": "Succeeded"}, "fatal"),
    ],
)
def test_pod_progress(status: dict[str, Any], expected: str) -> None:
    progress = pod_progress({"metadata": {}, "status": status})
    kind = "ready" if progress.ready else "image" if progress.image_problem else "fatal" if progress.fatal else "note"
    assert kind == expected


# ---------------------------------------------------------------------------------------- destroy, list, logs, relabel


async def test_destroy_deletes_everything_and_is_idempotent() -> None:
    provider, kube, _ = make()
    handle = await provider.create(spec(), owner="alice", task_id="task-1")
    kube.gc = False  # prove destroy does not rely on garbage collection
    await provider.destroy(handle.id)
    assert kube.objects == {}
    pod_delete = kube.requests_of("DELETE", "pods")[0]
    assert pod_delete.body is not None and pod_delete.body["propagationPolicy"] == "Background"
    await provider.destroy(handle.id)  # again: no error
    await provider.destroy("cf-never-existed-abc123")


async def test_destroy_never_touches_other_objects() -> None:
    provider, kube, _ = make()
    kube.objects[("pods", "cf-someone-else-123456")] = {"metadata": {"name": "cf-someone-else-123456", "labels": {}}}
    await provider.destroy("cf-someone-else-123456")
    await provider.destroy("kube-dns")
    assert ("pods", "cf-someone-else-123456") in kube.objects
    assert kube.requests_of("DELETE", "pods") == []


async def test_list_reads_labels_from_the_annotation_and_filters_by_owner() -> None:
    provider, kube, _ = make()
    first = await provider.create(spec(), owner="alice@example.com", task_id="task-1")
    second = await provider.create(spec(ttl_seconds=7200), owner="bob", task_id="task-2")
    kube.mark_ready(first.id)

    infos = await provider.list()
    assert {info.id for info in infos} == {first.id, second.id}
    by_id = {info.id: info for info in infos}
    alice = by_id[first.id]
    assert alice.provider == "kubernetes"
    assert alice.owner == "alice@example.com"
    assert alice.task_id == "task-1"
    assert alice.status == "running"
    assert alice.url == first.url
    assert alice.created_at == START
    assert alice.expires_at == first.expires_at
    assert alice.image == "registry.example.com/codefactory-sandbox:1.73.1"
    assert by_id[second.id].status == "pending"
    assert by_id[second.id].url is None

    only_alice = await provider.list(owner="alice@example.com")
    assert [info.id for info in only_alice] == [first.id]
    selector = kube.requests_of("GET", "pods")[-1].params["labelSelector"]
    assert selector == f"codefactory.managed=true,codefactory.owner={label_value('alice@example.com')}"


async def test_logs_are_tailed_and_redacted() -> None:
    provider, kube, _ = make()
    handle = await provider.create(spec(), owner="alice", task_id="task-1")
    kube.logs[handle.id] = (
        "\n".join(f"line {i}" for i in range(10)) + "\nAuthorization: Bearer abcdefghijklmnop0123456789"
    )
    text = await provider.logs(handle.id, tail=3)
    assert "line 8" in text and "line 6" not in text
    assert "abcdefghijklmnop0123456789" not in text
    call = kube.requests_of("GET", "pods")[-1]
    assert call.sub == "log"
    assert call.params == {"container": "agent-server", "tailLines": "3"}


async def test_logs_of_a_container_not_started_yet_and_of_a_missing_sandbox() -> None:
    provider, kube, _ = make()
    handle = await provider.create(spec(), owner="alice", task_id="task-1")
    kube.not_started.add(handle.id)
    assert await provider.logs(handle.id) == ""
    with pytest.raises(SandboxError) as caught:
        await provider.logs("cf-missing-abc123")
    assert caught.value.code == "sandbox_not_found"


async def test_relabel_hands_a_sandbox_to_another_owner() -> None:
    provider, kube, _ = make()
    handle = await provider.create(spec(labels={"stale": "yes"}), owner="pool", task_id="pool-1")
    new_expiry = START + timedelta(hours=1)
    await provider.relabel(
        handle.id, owner="alice", task_id="task-9", expires_at=new_expiry, labels={"codefactory.profile": "default"}
    )
    patch = kube.requests_of("PATCH", "pods")[0]
    assert patch.content_type == "application/merge-patch+json"
    pod = kube.get("pods", handle.id)
    assert pod is not None
    labels = pod["metadata"]["labels"]
    assert labels[LABEL_OWNER] == "alice"
    assert labels[LABEL_TASK_ID] == "task-9"
    assert labels["codefactory.profile"] == "default"
    assert "stale" not in labels
    assert labels[LABEL_SANDBOX] == handle.id
    (info,) = await provider.list(owner="alice")
    assert info.task_id == "task-9"
    assert info.expires_at == new_expiry
    assert info.created_at == START
    assert await provider.list(owner="pool") == []


async def test_from_settings() -> None:
    settings = Settings(_env_file=None, k8s_namespace="sandboxes", k8s_runtime_class="kata")  # type: ignore[call-arg]
    provider = KubernetesSandboxProvider.from_settings(settings, egress_proxy=PROXY, cpu_request_ratio=1.0)
    assert provider.options.namespace == "sandboxes"
    assert provider.options.runtime_class == "kata"
    assert provider.options.egress_proxy == PROXY
    assert provider.options.cpu_request_ratio == 1.0


async def test_a_live_app_is_reached_by_the_live_gateway_only() -> None:
    gateway = PeerSelector("codefactory", {"app.kubernetes.io/name": "codefactory-live-gateway"})
    provider, kube, _ = make(KubernetesOptions(live_gateway=gateway, live_max_s=3600))
    handle = await provider.create(spec(), owner="alice", task_id="task-1")
    policy = kube.requests_of("POST", "networkpolicies")[0].body
    assert policy is not None
    worker, live = policy["spec"]["ingress"]
    assert worker["ports"] == [{"protocol": "TCP", "port": 8000}]
    assert live == {"from": [gateway.peer()], "ports": [{"protocol": "TCP", "port": 9000}]}
    service = kube.requests_of("POST", "services")[0].body
    assert service is not None and [p["port"] for p in service["spec"]["ports"]] == [8000, 9000]
    assert await provider.live_url(handle.id) == f"http://{handle.id}.codefactory-sandboxes.svc:9000"
    pod = kube.get("pods", handle.id)
    assert pod is not None and pod["spec"]["activeDeadlineSeconds"] == spec().ttl_seconds + 600 + 3600
    assert await provider.live_url("cf-gone-abc123") is None

    without, kube, _ = make()
    handle = await without.create(spec(), owner="alice", task_id="task-1")
    assert await without.live_url(handle.id) is None
