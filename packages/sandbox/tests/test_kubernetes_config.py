"""Finding and authenticating to the Kubernetes API: in-cluster, kubeconfig, exec plugins. No cluster needed."""

from __future__ import annotations

import base64
import json
import ssl
import sys
from pathlib import Path

import httpx
import pytest
import yaml
from pydantic import SecretStr

from codefactory.core import SandboxError
from codefactory.sandbox.kubernetes_config import (
    ExecPlugin,
    KubeConfig,
    KubeTokenAuth,
    kubeconfig_from_file,
    load_kube_config,
    run_exec_plugin,
)

FAKE_TOKEN = "fake-token-for-tests"  # noqa: S105 - test value


def write_kubeconfig(path: Path, user: dict[str, object], cluster: dict[str, object] | None = None) -> Path:
    document = {
        "apiVersion": "v1",
        "kind": "Config",
        "current-context": "dev",
        "contexts": [{"name": "dev", "context": {"cluster": "c1", "user": "u1", "namespace": "work"}}],
        "clusters": [{"name": "c1", "cluster": cluster or {"server": "https://k8s.example.test:6443"}}],
        "users": [{"name": "u1", "user": user}],
    }
    path.write_text(yaml.safe_dump(document))
    return path


def test_in_cluster_config_wins(tmp_path: Path) -> None:
    (tmp_path / "token").write_text(FAKE_TOKEN)
    (tmp_path / "namespace").write_text("codefactory\n")
    config = load_kube_config(
        env={"KUBERNETES_SERVICE_HOST": "10.0.0.1", "KUBERNETES_SERVICE_PORT": "443"}, service_account_dir=tmp_path
    )
    assert config.source == "in-cluster"
    assert config.server == "https://10.0.0.1:443"
    assert config.token_file == tmp_path / "token"
    assert config.namespace == "codefactory"
    assert config.ca_file is None


def test_in_cluster_ipv6_host(tmp_path: Path) -> None:
    (tmp_path / "token").write_text(FAKE_TOKEN)
    config = load_kube_config(env={"KUBERNETES_SERVICE_HOST": "fd00::1"}, service_account_dir=tmp_path)
    assert config.server == "https://[fd00::1]:443"


def test_kubeconfig_with_token_and_ca_data(tmp_path: Path) -> None:
    ca = "-----BEGIN CERTIFICATE-----\nnot-a-real-cert\n-----END CERTIFICATE-----\n"
    path = write_kubeconfig(
        tmp_path / "config",
        {"token": FAKE_TOKEN},
        {
            "server": "https://k8s.example.test:6443",
            "certificate-authority-data": base64.b64encode(ca.encode()).decode(),
        },
    )
    config = load_kube_config(env={"KUBECONFIG": str(path)}, service_account_dir=tmp_path / "none")
    assert config.server == "https://k8s.example.test:6443"
    assert config.token is not None and config.token.get_secret_value() == FAKE_TOKEN
    assert config.ca_data == ca
    assert config.namespace == "work"
    assert FAKE_TOKEN not in repr(config)


def test_kubeconfig_relative_paths_and_client_cert_files(tmp_path: Path) -> None:
    (tmp_path / "client.crt").write_text("CERT")
    (tmp_path / "client.key").write_text("KEY")
    path = write_kubeconfig(
        tmp_path / "config",
        {"client-certificate": "client.crt", "client-key": "client.key"},
        {"server": "https://k8s.example.test", "certificate-authority": "ca.crt", "insecure-skip-tls-verify": True},
    )
    config = kubeconfig_from_file(path)
    assert config.ca_file == tmp_path / "ca.crt"
    assert config.client_cert_data is not None and config.client_cert_data.get_secret_value() == "CERT"
    assert config.client_key_data is not None and config.client_key_data.get_secret_value() == "KEY"
    assert config.ssl_context() is False  # insecure-skip-tls-verify


def test_bad_client_certificate_is_reported_without_content(tmp_path: Path) -> None:
    config = KubeConfig(
        server="https://k8s.example.test", client_cert_data=SecretStr("CERT"), client_key_data=SecretStr("KEY")
    )
    with pytest.raises(SandboxError) as caught:
        config.ssl_context()
    assert caught.value.code == "kubernetes_unavailable"
    assert "KEY" not in caught.value.message


def test_default_ssl_context_verifies() -> None:
    context = KubeConfig(server="https://k8s.example.test").ssl_context()
    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED


def test_missing_configuration_says_what_was_tried(tmp_path: Path) -> None:
    with pytest.raises(SandboxError) as caught:
        load_kube_config(env={"HOME": str(tmp_path)}, service_account_dir=tmp_path / "none")
    assert caught.value.code == "kubernetes_unavailable"
    assert str(tmp_path / ".kube" / "config") in caught.value.message


@pytest.mark.parametrize(
    ("user", "fragment"),
    [({"auth-provider": {"name": "gcp"}}, "auth-provider"), ({}, None)],
)
def test_kubeconfig_auth_variants(tmp_path: Path, user: dict[str, object], fragment: str | None) -> None:
    path = write_kubeconfig(tmp_path / "config", user)
    if fragment is None:
        assert kubeconfig_from_file(path).auth() is None
        return
    with pytest.raises(SandboxError) as caught:
        kubeconfig_from_file(path)
    assert fragment in caught.value.message


def test_unknown_context(tmp_path: Path) -> None:
    path = write_kubeconfig(tmp_path / "config", {"token": FAKE_TOKEN})
    with pytest.raises(SandboxError) as caught:
        kubeconfig_from_file(path, context="prod")
    assert "prod" in caught.value.message


def _plugin_script(tmp_path: Path, payload: object, exit_code: int = 0) -> ExecPlugin:
    script = tmp_path / "plugin.py"
    script.write_text(f"import json, sys\nprint(json.dumps({payload!r}))\nsys.exit({exit_code})\n")
    return ExecPlugin(command=sys.executable, args=("-I", str(script)))


def test_exec_plugin_token(tmp_path: Path) -> None:
    payload = {"kind": "ExecCredential", "status": {"token": FAKE_TOKEN, "expirationTimestamp": "2030-01-01T00:00:00Z"}}
    token, expires = run_exec_plugin(_plugin_script(tmp_path, payload))
    assert token.get_secret_value() == FAKE_TOKEN
    assert expires is not None and expires.year == 2030


def test_exec_plugin_failures(tmp_path: Path) -> None:
    with pytest.raises(SandboxError) as caught:
        run_exec_plugin(_plugin_script(tmp_path, {"status": {}}))
    assert "no token" in caught.value.message
    with pytest.raises(SandboxError) as caught:
        run_exec_plugin(_plugin_script(tmp_path, {"status": {"token": FAKE_TOKEN}}, exit_code=3))
    assert "exit code 3" in caught.value.message
    assert FAKE_TOKEN not in caught.value.message


def test_kubeconfig_exec_entry(tmp_path: Path) -> None:
    path = write_kubeconfig(
        tmp_path / "config",
        {"exec": {"command": "aws", "args": ["eks", "get-token"], "env": [{"name": "AWS_PROFILE", "value": "dev"}]}},
    )
    config = kubeconfig_from_file(path)
    assert config.exec_plugin == ExecPlugin(command="aws", args=("eks", "get-token"), env={"AWS_PROFILE": "dev"})


async def test_token_file_is_reread_on_every_request(tmp_path: Path) -> None:
    token_file = tmp_path / "token"
    token_file.write_text("first-fake-token\n")
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization"))
        return httpx.Response(200, json={})

    config = KubeConfig(server="https://k8s.example.test", token_file=token_file)
    async with config.client(transport=httpx.MockTransport(handler)) as client:
        await client.get("/api")
        token_file.write_text("second-fake-token\n")
        await client.get("/api")
    assert seen == ["Bearer first-fake-token", "Bearer second-fake-token"]


async def test_exec_token_is_cached(tmp_path: Path) -> None:
    counter = tmp_path / "count"
    script = tmp_path / "plugin.py"
    script.write_text(
        "import json, pathlib\n"
        f"p = pathlib.Path({str(counter)!r})\n"
        "n = int(p.read_text()) + 1 if p.exists() else 1\n"
        "p.write_text(str(n))\n"
        "print(json.dumps({'status': {'token': f'fake-{n}', 'expirationTimestamp': '2099-01-01T00:00:00Z'}}))\n"
    )
    auth = KubeTokenAuth(token=None, token_file=None, exec_plugin=ExecPlugin(sys.executable, ("-I", str(script))))
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization"))
        return httpx.Response(200, json=json.loads("{}"))

    async with httpx.AsyncClient(
        base_url="https://k8s.example.test", auth=auth, transport=httpx.MockTransport(handler)
    ) as c:
        await c.get("/a")
        await c.get("/b")
    assert seen == ["Bearer fake-1", "Bearer fake-1"]
