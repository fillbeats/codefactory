"""deploy/: every manifest parses, the worker's Role grants exactly what the Kubernetes driver uses, every Pod meets
the "restricted" Pod Security Standard, and compose keeps ports on 127.0.0.1 and secrets out of the files."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
import yaml
from pydantic import SecretStr

from codefactory.contracts import SandboxSpec
from codefactory.core import Settings
from codefactory.core.testing import FakeClock
from codefactory.sandbox.kubernetes import DEPLOYED_EGRESS_PROXY, KubernetesOptions, KubernetesSandboxProvider
from codefactory.sandbox.kubernetes_config import KubeConfig

from .fake_kube import FakeKube

ROOT = Path(__file__).resolve().parents[3]
DEPLOY = ROOT / "deploy"
K8S = DEPLOY / "k8s"


def documents(path: Path) -> list[dict[str, Any]]:
    return [cast(dict[str, Any], doc) for doc in yaml.safe_load_all(path.read_text()) if doc]


def all_k8s() -> dict[tuple[str, str], dict[str, Any]]:
    found: dict[tuple[str, str], dict[str, Any]] = {}
    for path in sorted(K8S.rglob("*.yaml")):
        if path.name == "kustomization.yaml":
            continue
        for doc in documents(path):
            found[(doc["kind"], doc["metadata"]["name"])] = doc
    return found


def test_every_manifest_parses_and_is_named() -> None:
    paths = sorted(K8S.rglob("*.yaml"))
    assert len(paths) >= 10
    for path in paths:
        for doc in documents(path):
            assert doc.get("apiVersion"), path
            assert doc.get("kind"), path
            if doc["kind"] != "Kustomization":
                assert doc["metadata"].get("name"), path


def test_kustomization_lists_existing_files_only() -> None:
    (kustomization,) = documents(K8S / "kustomization.yaml")
    for resource in kustomization["resources"]:
        assert (K8S / resource).is_file(), resource
    assert "secret.example.yaml" not in kustomization["resources"]


async def test_role_grants_exactly_what_the_driver_uses() -> None:
    async def ok(_: str) -> int:
        return 200

    kube = FakeKube()
    provider = KubernetesSandboxProvider(
        config=KubeConfig(server="https://kube.test", token=SecretStr("fake")),
        transport=kube.transport(),
        clock=FakeClock(datetime(2026, 12, 20, tzinfo=UTC)),
        probe=ok,
    )
    handle = await provider.create(SandboxSpec(image="img"), owner="pool", task_id="pool-1")
    kube.mark_ready(handle.id)
    await provider.wait_ready(handle)
    await provider.list(owner="alice")
    await provider.logs(handle.id)
    await provider.relabel(handle.id, owner="alice", task_id="t", expires_at=handle.expires_at, labels={})
    await provider.destroy(handle.id)

    role = all_k8s()[("Role", "codefactory-sandbox-manager")]
    assert role["metadata"]["namespace"] == KubernetesOptions().namespace
    granted = {
        (group, resource, verb)
        for rule in role["rules"]
        for group in rule["apiGroups"]
        for resource in rule["resources"]
        for verb in rule["verbs"]
    }
    assert kube.verbs_used() == granted


def test_role_is_bound_to_the_worker_only() -> None:
    manifests = all_k8s()
    binding = manifests[("RoleBinding", "codefactory-worker-sandbox-manager")]
    assert binding["subjects"] == [{"kind": "ServiceAccount", "name": "codefactory-worker", "namespace": "codefactory"}]
    assert not any(kind == "ClusterRole" or kind == "ClusterRoleBinding" for kind, _ in manifests)


def _assert_restricted(pod_spec: dict[str, Any], where: str) -> None:
    security = pod_spec.get("securityContext") or {}
    assert security.get("runAsNonRoot") is True, where
    assert (security.get("seccompProfile") or {}).get("type") == "RuntimeDefault", where
    assert not pod_spec.get("hostNetwork") and not pod_spec.get("hostPID") and not pod_spec.get("hostIPC"), where
    for volume in pod_spec.get("volumes") or []:
        assert "hostPath" not in volume, where
    for container in pod_spec["containers"]:
        context = container.get("securityContext") or {}
        assert context.get("allowPrivilegeEscalation") is False, where
        assert context.get("capabilities", {}).get("drop") == ["ALL"], where
        assert not context.get("privileged"), where
        assert "resources" in container and container["resources"].get("limits"), where


def test_every_pod_template_meets_the_restricted_standard() -> None:
    checked = 0
    for (kind, name), doc in all_k8s().items():
        if kind in {"Deployment", "Job"}:
            _assert_restricted(doc["spec"]["template"]["spec"], name)
            checked += 1
    assert checked >= 4


def test_sandbox_pod_meets_the_restricted_standard() -> None:
    from codefactory.sandbox.kubernetes import build_pod

    pod = build_pod(
        SandboxSpec(image="img"),
        name="cf-x-abc123",
        labels={},
        docker_labels={},
        options=KubernetesOptions(runtime_class="gvisor"),
    )
    _assert_restricted(pod["spec"], "sandbox")
    namespaces = {name: doc for (kind, name), doc in all_k8s().items() if kind == "Namespace"}
    for doc in namespaces.values():
        assert doc["metadata"]["labels"]["pod-security.kubernetes.io/enforce"] == "restricted"
    assert KubernetesOptions().namespace in namespaces


def test_worker_matches_what_sandbox_network_policies_admit() -> None:
    options = KubernetesOptions()
    worker = all_k8s()[("Deployment", "codefactory-worker")]
    assert worker["metadata"]["namespace"] == options.workers.namespace
    labels = worker["spec"]["template"]["metadata"]["labels"]
    assert all(labels.get(key) == value for key, value in options.workers.labels.items())
    ports = {port["containerPort"] for port in worker["spec"]["template"]["spec"]["containers"][0]["ports"]}
    assert options.model_proxy_port in ports
    env = {item["name"]: item for item in worker["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert env["CF_MODEL_PROXY_URL"]["value"] == f"http://$(POD_IP):{options.model_proxy_port}"
    config = all_k8s()[("ConfigMap", "codefactory-config")]
    assert config["data"]["CF_SANDBOX_PROVIDER"] == "kubernetes"
    assert config["data"]["CF_K8S_NAMESPACE"] == options.namespace


def test_autoscaling_targets_the_worker() -> None:
    manifests = all_k8s()
    scaled = manifests[("ScaledObject", "codefactory-worker")]
    assert scaled["spec"]["scaleTargetRef"]["name"] == "codefactory-worker"
    assert scaled["spec"]["triggers"][0]["type"] == "postgresql"
    hpa = manifests[("HorizontalPodAutoscaler", "codefactory-worker")]
    assert hpa["spec"]["scaleTargetRef"]["name"] == "codefactory-worker"
    assert manifests[("Job", "codefactory-migrate")]["spec"]["template"]["spec"]["containers"][0]["command"] == [
        "python",
        "-m",
        "codefactory.store.migrate",
    ]


def test_examples_hold_only_placeholders() -> None:
    secret = all_k8s()[("Secret", "codefactory-secrets")]
    for value in secret["stringData"].values():
        assert "REPLACE_ME" in value
    for line in (DEPLOY / ".env.example").read_text().splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        name, _, value = line.partition("=")
        if any(word in name for word in ("SECRET", "TOKEN", "KEY", "PASSWORD")):
            assert value.startswith("replace-"), name


@pytest.fixture
def compose() -> dict[str, Any]:
    (doc,) = documents(DEPLOY / "docker-compose.yml")
    return doc


def test_compose_services_and_exposure(compose: dict[str, Any]) -> None:
    services = compose["services"]
    assert {"postgres", "migrate", "api", "worker", "egress-proxy"} <= set(services)
    for name, service in services.items():
        for port in service.get("ports") or []:
            assert str(port).startswith("127.0.0.1:"), name
    assert "/var/run/docker.sock:/var/run/docker.sock" in services["worker"]["volumes"]
    assert not any("docker.sock" in str(volume) for volume in services["api"].get("volumes") or [])
    assert services["egress-proxy"]["profiles"] == ["allowlist"]
    assert services["api"]["build"]["dockerfile"] == "deploy/api.Dockerfile"
    assert services["worker"]["build"]["dockerfile"] == "deploy/worker.Dockerfile"


def test_dockerfiles_run_as_non_root_and_start_the_apps() -> None:
    for app in ("api", "worker"):
        text = (DEPLOY / f"{app}.Dockerfile").read_text()
        assert "USER 10001:10001" in text
        assert f'CMD ["python", "-m", "codefactory.{app}"' in text
        assert "--frozen" in text
        assert (DEPLOY / f"{app}.Dockerfile.dockerignore").is_file()


def test_the_api_container_listens_where_compose_and_kubernetes_send_traffic() -> None:
    """``python -m codefactory.api`` defaults to 127.0.0.1:8780 for local use; the image must override both."""
    cmd = next(line for line in (DEPLOY / "api.Dockerfile").read_text().splitlines() if line.startswith("CMD"))
    assert '"--host", "0.0.0.0"' in cmd and '"--port", "8080"' in cmd
    api = next(d for d in documents(DEPLOY / "k8s" / "api.yaml") if d.get("kind") == "Deployment")
    ports = api["spec"]["template"]["spec"]["containers"][0]["ports"]
    assert [p["containerPort"] for p in ports] == [8080]
    compose = yaml.safe_load((DEPLOY / "docker-compose.yml").read_text())
    assert any(str(p).endswith(":8080") for p in compose["services"]["api"]["ports"])


def test_the_allowlist_setting_finds_the_deployed_egress_proxy() -> None:
    """CF_SANDBOX_NETWORK=allowlist on Kubernetes once had no way to name the proxy: every task failed. And the proxy
    was given no list, which means nothing is allowed."""
    objects = all_k8s()
    deployment, service = (objects[(kind, "codefactory-egress-proxy")] for kind in ("Deployment", "Service"))
    meta, port = service["metadata"], service["spec"]["ports"][0]["port"]
    assert DEPLOYED_EGRESS_PROXY.url == f"http://{meta['name']}.{meta['namespace']}.svc:{port}"
    assert DEPLOYED_EGRESS_PROXY.port == port
    assert DEPLOYED_EGRESS_PROXY.pods.namespace == deployment["metadata"]["namespace"]
    labels = deployment["spec"]["template"]["metadata"]["labels"]
    assert DEPLOYED_EGRESS_PROXY.pods.labels.items() <= labels.items()
    env = {e["name"]: e["value"] for e in deployment["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert env["ALLOW_HOSTS"].split(",") == Settings.model_fields["network_allowlist"].get_default(
        call_default_factory=True
    )
    settings = Settings(sandbox_provider="kubernetes", sandbox_network="allowlist")
    assert KubernetesSandboxProvider.from_settings(settings).options.egress_proxy == DEPLOYED_EGRESS_PROXY
    assert KubernetesSandboxProvider.from_settings(Settings()).options.egress_proxy is None
