"""deploy/: every manifest parses, the worker's Role grants exactly what the Kubernetes driver uses, every Pod meets
the "restricted" Pod Security Standard, and compose keeps ports on 127.0.0.1 and secrets out of the files."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
import yaml
from pydantic import SecretStr

from codefactory.contracts import SandboxSpec
from codefactory.core import Settings
from codefactory.core.testing import FakeClock
from codefactory.sandbox.kubernetes import (
    DEPLOYED_EGRESS_PROXY,
    DEPLOYED_LIVE_GATEWAY,
    LIVE_PORT,
    KubernetesOptions,
    KubernetesSandboxProvider,
)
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
    # These two need an address of their own, which only the operator has: without a profile the README's plain
    # ``up`` left the machine gateway starting and ending forever (evals/deployments C0).
    example = (DEPLOY / ".env.example").read_text()
    for name, profile, setting in (
        ("machine-gateway", "machines", "CF_MACHINE_PUBLIC_URL"),
        ("live-gateway", "live", "CF_LIVE_URL_TEMPLATE"),
    ):
        assert services[name]["profiles"] == [profile]
        assert f"# {setting}=https://" in example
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


def test_the_api_has_the_profiles_and_the_screenshots(compose: dict[str, Any]) -> None:
    """Without the first the plugin page offers no model, without the second no task card has a picture (D-83)."""
    image = (DEPLOY / "api.Dockerfile").read_text()
    assert "COPY profiles/ /app/profiles/" in image and "CF_PROFILES_DIR=/app/profiles" in image
    services = compose["services"]
    written = services["worker"]["environment"]["CF_ARTIFACTS_DIR"]
    assert services["api"]["environment"]["CF_ARTIFACTS_DIR"] == written
    assert "artifacts:/data" in services["worker"]["volumes"]
    assert services["api"]["volumes"] == ["artifacts:/data:ro"]  # it shows them, it writes none

    def pod(name: str) -> dict[str, Any]:
        found = next(d for d in documents(DEPLOY / "k8s" / f"{name}.yaml") if d.get("kind") == "Deployment")
        return found["spec"]["template"]["spec"]

    def artifacts(spec: dict[str, Any]) -> tuple[Any, ...]:
        (container,) = spec["containers"]
        folder = next(e["value"] for e in container["env"] if e["name"] == "CF_ARTIFACTS_DIR")
        mount = next(m for m in container["volumeMounts"] if m["name"] == "artifacts")
        claim = next(v for v in spec["volumes"] if v["name"] == "artifacts")["persistentVolumeClaim"]["claimName"]
        return folder, mount["mountPath"], claim, mount.get("readOnly", False)

    assert artifacts(pod("worker")) == (written, "/data", "codefactory-artifacts", False)
    assert artifacts(pod("api")) == (written, "/data", "codefactory-artifacts", True)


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


def test_the_live_gateway_is_deployed_and_can_reach_little_else() -> None:
    """Live apps were on by default and nothing in deploy/ served their links. It stands on the internet in front of
    code an agent wrote: of the secrets it gets the database address only."""
    objects = all_k8s()
    deployment = objects[("Deployment", "codefactory-live-gateway")]
    labels = deployment["spec"]["template"]["metadata"]["labels"]
    assert DEPLOYED_LIVE_GATEWAY.namespace == deployment["metadata"]["namespace"]
    assert DEPLOYED_LIVE_GATEWAY.labels.items() <= labels.items()
    (container,) = deployment["spec"]["template"]["spec"]["containers"]
    assert "envFrom" not in container
    secrets = [
        e["valueFrom"]["secretKeyRef"]["key"] for e in container["env"] if "secretKeyRef" in e.get("valueFrom", {})
    ]
    assert secrets == ["CF_LIVE_DATABASE_URL"]
    policy = objects[("NetworkPolicy", "codefactory-live-gateway")]["spec"]
    assert policy["podSelector"]["matchLabels"].items() <= labels.items()
    assert [port["port"] for rule in policy["egress"] for port in rule["ports"]] == [53, 53, LIVE_PORT, 5432]
    assert "live-gateway.yaml" in documents(K8S / "kustomization.yaml")[0]["resources"]

    config = objects[("ConfigMap", "codefactory-config")]["data"]
    settings = Settings(superfill_url=config["CF_SUPERFILL_URL"], live_url_template=config["CF_LIVE_URL_TEMPLATE"])
    assert settings.live_off_reason() is None and not settings.live_shares_a_site()
    options = KubernetesSandboxProvider.from_settings(settings).options
    assert options.live_gateway == DEPLOYED_LIVE_GATEWAY and options.live_max_s == settings.live_max_s
    host = config["CF_LIVE_URL_TEMPLATE"].replace("{token}", "*").removeprefix("https://").rstrip("/")
    assert objects[("Ingress", "codefactory-live-gateway")]["spec"]["rules"][0]["host"] == host


def test_compose_gives_the_live_gateway_no_other_secret(compose: dict[str, Any]) -> None:
    service = compose["services"]["live-gateway"]
    assert service["profiles"] == ["live"] and "env_file" not in service and "volumes" not in service
    assert set(service["environment"]) == {
        "CF_LIVE_DATABASE_URL",
        "CF_LIVE_URL_TEMPLATE",
        "CF_LIVE_IDLE_S",
        "CF_LOG_FORMAT",
    }
    assert "//codefactory_live:" in service["environment"]["CF_LIVE_DATABASE_URL"]
    assert (
        compose["services"]["migrate"]["environment"]["CF_LIVE_DATABASE_URL"].split("@")[0]
        == (service["environment"]["CF_LIVE_DATABASE_URL"].split("@")[0])
    )
    assert service["command"][3:5] == ["--host", "127.0.0.1"], "TLS in front, never the port itself"
    assert "--package codefactory-live" in (DEPLOY / "api.Dockerfile").read_text()


# What each process reads. The machine gateway and the API face the internet, the worker runs what agents wrote.
NEEDS = {
    "codefactory-api": {"CF_DATABASE_URL", "CF_SUPERFILL_SECRET"},
    "codefactory-migrate": {"CF_DATABASE_URL", "CF_LIVE_DATABASE_URL"},
    "codefactory-live-gateway": {"CF_LIVE_DATABASE_URL"},
    "codefactory-worker": {"CF_DATABASE_URL", "CF_INTERNAL_SERVICE_TOKEN", "CF_VIZHI_API_KEY", "CF_VAULT_KEY"},
}
NEEDS["codefactory-machine-gateway"] = NEEDS["codefactory-worker"] - {"CF_VAULT_KEY"}


def test_each_process_gets_only_the_secrets_it_reads() -> None:
    """Every process once got all of them, so a hole in the one on the internet also gave away the key that signs
    users' identities."""
    objects = all_k8s()
    names = set(objects[("Secret", "codefactory-secrets")]["stringData"])
    for name, needed in NEEDS.items():
        doc = objects.get(("Deployment", name)) or objects[("Job", name)]
        (container,) = doc["spec"]["template"]["spec"]["containers"]
        env = {item["name"]: item for item in container.get("env", [])}
        everything = any("secretRef" in source for source in container.get("envFrom", []))
        blank = {n for n, item in env.items() if item.get("value") == ""}
        given = {n for n, item in env.items() if "secretKeyRef" in item.get("valueFrom", {})}
        assert (names - blank if everything else given) == needed, name


def test_compose_keeps_them_apart_too(compose: dict[str, Any]) -> None:
    secret = {"CF_SUPERFILL_SECRET", "CF_INTERNAL_SERVICE_TOKEN", "CF_VIZHI_API_KEY", "CF_VAULT_KEY", "GITHUB_TOKEN"}
    opens_tokens = {"CF_USER_TOKENS_KEY"}  # optional (D-101), so not in the example Secret; the API must not have it
    secret |= opens_tokens
    for name, needed in (
        ("api", {"CF_SUPERFILL_SECRET"}),
        ("worker", NEEDS["codefactory-worker"] | opens_tokens),
        ("machine-gateway", NEEDS["codefactory-machine-gateway"] | opens_tokens),
    ):
        blank = {key for key, value in compose["services"][name]["environment"].items() if value == ""}
        assert blank == secret - needed, name
    assert "env_file" not in compose["services"]["migrate"]


def test_the_migrations_need_only_what_exists_before_the_rest_is_applied() -> None:
    """README step 4 applies the Job before ``kubectl apply -k``: anything else it names would keep it waiting forever
    (evals/deployments/k8s.py K0 found it waiting for its service account and the ConfigMap)."""
    job = documents(K8S / "migrations-job.yaml")
    assert [doc["kind"] for doc in job] == ["Job"]
    pod = job[0]["spec"]["template"]["spec"]
    assert "serviceAccountName" not in pod
    assert all(set(volume) == {"name", "emptyDir"} for volume in pod["volumes"])
    container = pod["containers"][0]
    assert "envFrom" not in container
    names = {str(source) for var in container["env"] for source in (var.get("valueFrom") or {}).values()}
    assert names and all("codefactory-secrets" in name for name in names)


# --- docker-compose.laptops.yml: users' computers only, in Coolify (D-85) ---------------------------------------------

LAPTOPS = "docker-compose.laptops.yml"
# The process of each service, and the secrets it is given. Coolify gives every container every variable.
GIVEN = {
    "codefactory-postgres": {"POSTGRES_PASSWORD"},
    "codefactory-migrate": {"POSTGRES_PASSWORD"},
    "codefactory-api": {"POSTGRES_PASSWORD", "SUPERFILL_SECRET"},
    "codefactory-worker": {"POSTGRES_PASSWORD", "SUPERFILL_SERVICE_TOKEN"},
    "codefactory-machines": {"POSTGRES_PASSWORD", "SUPERFILL_SERVICE_TOKEN", "VIZHI_API_KEY", "USER_TOKENS_KEY"},
}


@pytest.fixture
def laptops() -> dict[str, Any]:
    (doc,) = documents(DEPLOY / LAPTOPS)
    return doc


def test_in_coolify_each_process_gets_only_its_secrets(laptops: dict[str, Any]) -> None:
    """Coolify puts the real value back where a file has an empty one, so ``CF_SUPERFILL_SECRET: ""`` kept nothing from
    the gateway on the internet. Here each secret has a name no process reads, and stands for something else in every
    container that must not have it."""
    withheld = laptops["x-withheld"]
    assert set(withheld) == set.union(*GIVEN.values()) and set(withheld.values()) == {"withheld"}
    assert not [name for name in withheld if name.startswith("CF_")]
    assert set(laptops["services"]) == set(GIVEN)
    for name, service in laptops["services"].items():
        environment: dict[str, str] = service["environment"]
        assert "" not in environment.values(), f"{name}: Coolify replaces an empty value"
        used = {secret for secret in withheld if any(f"${{{secret}:" in value for value in environment.values())}
        assert used == GIVEN[name], name
        own = {"POSTGRES_PASSWORD"} if name == "codefactory-postgres" else set[str]()
        assert {key for key in withheld if environment[key] != "withheld"} == own, name


def test_the_laptops_deployment_stands_beside_superfill(laptops: dict[str, Any]) -> None:
    services = laptops["services"]
    for name, service in services.items():
        assert not service.get("ports") and "network_mode" not in service and service.get("mem_limit", name), name
        assert "docker.sock" not in str(service), name
        # Superfill's network has other projects in it, and some of them a "postgres" too.
        assert name.startswith("codefactory-")
        assert service.get("networks") == (["default", "superfill"] if name == "codefactory-api" else None), name
        if name != "codefactory-postgres":
            assert service["read_only"] is True and service["cap_drop"] == ["ALL"], name
            assert service["security_opt"] == ["no-new-privileges:true"], name
            assert service["build"]["context"] == ".." and (ROOT / service["build"]["dockerfile"]).is_file(), name
        settings = {key: value for key, value in service["environment"].items() if key.startswith("CF_")}
        assert {key.removeprefix("CF_").lower() for key in settings} <= set(Settings.model_fields), name
        if name not in ("codefactory-postgres", "codefactory-migrate"):
            assert settings["CF_CLOUD_TASKS"] == "false", name
    assert services["codefactory-api"]["volumes"] == ["artifacts:/data:ro"]
    assert services["codefactory-migrate"]["restart"] == "no", "else Coolify starts it again and again"
    assert laptops["networks"] == {"superfill": {"name": "${SUPERFILL_NETWORK:-coolify}", "external": True}}


@pytest.mark.parametrize("file", ["docker-compose.yml", LAPTOPS])
def test_a_new_volume_is_filled_by_one_container(file: str) -> None:
    """Docker fills it from the image of whoever is created with it. Three at once: "mkdir …/_data/runs: file exists",
    and the first deployment had failed. The migration is created before all that wait for it."""
    (doc,) = documents(DEPLOY / file)
    users = {n: s for n, s in doc["services"].items() if any("artifacts:" in str(v) for v in s.get("volumes") or [])}
    (first,) = [name for name in users if name.endswith("migrate")]
    assert users[first]["volumes"] == ["artifacts:/data:ro"]
    assert len(users) >= 3 and all(first in s["depends_on"] for name, s in users.items() if name != first)


def test_the_readme_names_every_variable_coolify_asks_for() -> None:
    required = set(re.findall(r"\$\{([A-Z_]+):\?", (DEPLOY / LAPTOPS).read_text()))
    section = (DEPLOY / "README.md").read_text().split("## Option 3")[1].split("\n## ")[0]
    named = set(re.findall(r"^ *([A-Z_]+)=", section, re.M))
    assert required and required <= named
    assert "http://codefactory-api:8080" in section and ":8782`" in section
