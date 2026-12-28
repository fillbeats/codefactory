"""The network allow-list (step 5) against the fake Docker client: no daemon needed."""

from __future__ import annotations

from typing import cast

import docker
import pytest

from codefactory.contracts import SandboxSpec
from codefactory.core import SandboxError
from codefactory.sandbox import DockerSandboxProvider, EgressManager
from codefactory.sandbox.docker_provider import build_run_kwargs
from codefactory.sandbox.network import (
    EGRESS_IMAGE,
    LABEL_COMPONENT,
    SANDBOX_NETWORK,
    allow_hash,
    host_allowed,
    network_url,
    proxy_env,
    validate_allowlist,
)

from .fake_docker import FakeClient

# (host, allow-list, allowed?) — also run against the egress proxy's own matcher (test_egress_proxy.py)
HOST_CASES: list[tuple[str, list[str], bool]] = [
    ("github.com", ["github.com"], True),
    ("GitHub.com.", ["github.com"], True),
    ("api.github.com", ["github.com"], False),
    ("api.github.com", ["*.github.com"], True),
    ("a.b.github.com", ["*.github.com"], True),
    ("github.com", ["*.github.com"], False),
    ("evilgithub.com", ["*.github.com"], False),
    ("github.com.evil.io", ["github.com", "*.github.com"], False),
    ("pypi.org", [], False),
    ("10.0.0.5", ["10.0.0.5"], True),
    ("10.0.0.6", ["10.0.0.5"], False),
    ("[::1]", ["::1"], True),
    ("", ["*.github.com"], False),
]
# (host, port, allow-list, allowed?): one service of a host does not open the others
PORT_CASES: list[tuple[str, int, list[str], bool]] = [
    ("pypi.org", 443, ["pypi.org"], True),
    ("pypi.org", 80, ["pypi.org"], True),
    ("pypi.org", 22, ["pypi.org"], False),
    ("host.docker.internal", 8790, ["host.docker.internal:8790"], True),
    ("host.docker.internal", 8780, ["host.docker.internal:8790"], False),
    ("host.docker.internal", 443, ["host.docker.internal:8790"], False),
    ("a.example.com", 8443, ["*.example.com:8443"], True),
    ("a.example.com", 443, ["*.example.com:8443"], False),
    ("10.0.0.5", 5000, ["10.0.0.5:5000"], True),
    ("10.0.0.5", 5001, ["10.0.0.5:5000"], False),
    ("::1", 9000, ["[::1]:9000"], True),
    ("a.com", 8080, ["a.com", "a.com:8080"], True),
]


@pytest.mark.parametrize(("host", "allow", "expected"), HOST_CASES)
def test_host_allowed(host: str, allow: list[str], expected: bool) -> None:
    assert host_allowed(host, allow) is expected


@pytest.mark.parametrize(("host", "port", "allow", "expected"), PORT_CASES)
def test_host_allowed_on_a_port(host: str, port: int, allow: list[str], expected: bool) -> None:
    assert host_allowed(host, allow, port) is expected


def test_validate_allowlist_keeps_ports() -> None:
    assert validate_allowlist(["PyPI.org:443", "[::1]:80", "::1", "*.a.com:8443"]) == (
        "*.a.com:8443",
        "::1",
        "[::1]:80",
        "pypi.org:443",
    )


def test_validate_allowlist() -> None:
    assert validate_allowlist([" PyPI.org ", "*.github.com", "pypi.org", "", "10.1.2.3"]) == (
        "*.github.com",
        "10.1.2.3",
        "pypi.org",
    )
    for bad in [
        "http://github.com",
        "git hub.com",
        "*",
        "a.*.com",
        "github.com/path",
        "x:0",
        "x:99999",
        "x:y",
        "[::1",
        "[::1]80",
    ]:
        with pytest.raises(SandboxError) as info:
            validate_allowlist([bad])
        assert info.value.code == "network_allowlist_invalid"


def test_allow_hash_ignores_order() -> None:
    assert allow_hash(["a.com", "b.com"]) == allow_hash(["b.com", "a.com"])
    assert allow_hash(["a.com"]) != allow_hash(["b.com"])


def test_proxy_env_sets_both_spellings() -> None:
    env = proxy_env("http://codefactory-egress-x:3128")
    assert env["HTTP_PROXY"] == env["http_proxy"] == env["HTTPS_PROXY"] == env["https_proxy"]
    assert "127.0.0.1" in env["NO_PROXY"] and env["NO_PROXY"] == env["no_proxy"]
    assert "host.docker.internal" not in env["NO_PROXY"]  # model calls go through the proxy too


def test_network_url() -> None:
    attrs = {"NetworkSettings": {"Networks": {SANDBOX_NETWORK: {"IPAddress": "172.30.0.4"}}}}
    assert network_url(attrs) == "http://172.30.0.4:8000"
    assert network_url({"NetworkSettings": {"Networks": {"bridge": {"IPAddress": "1.2.3.4"}}}}) is None
    assert network_url({}) is None


# ------------------------------------------------------------------------------------------------ run kwargs


def allowlist_spec(*hosts: str, env: dict[str, str] | None = None) -> SandboxSpec:
    return SandboxSpec.model_validate(
        {
            "image": "codefactory-sandbox:local",
            "network": {"mode": "allowlist", "allow": list(hosts)},
            "env": env or {},
        }
    )


def test_open_mode_is_unchanged() -> None:
    spec = SandboxSpec(image="codefactory-sandbox:local")
    kwargs = build_run_kwargs(spec, labels={}, session_key="k", name="n", extra_hosts={"h": "host-gateway"})
    assert "network" not in kwargs
    # The live port (cf-live, 1.9.0) is published on loopback only, like the agent-server's.
    assert kwargs["ports"] == {"8000/tcp": ("127.0.0.1", 0), "9000/tcp": ("127.0.0.1", 0)}
    assert kwargs["extra_hosts"] == {"h": "host-gateway"}
    assert "HTTP_PROXY" not in kwargs["environment"]


def test_allowlist_mode_joins_only_the_internal_network() -> None:
    spec = allowlist_spec("pypi.org", env={"HTTPS_PROXY": "http://elsewhere:1", "FOO": "bar"})
    kwargs = build_run_kwargs(
        spec,
        labels={},
        session_key="k",
        name="n",
        extra_hosts={"host.docker.internal": "host-gateway"},
        proxy_url="http://codefactory-egress-abc:3128",
    )
    assert kwargs["network"] == SANDBOX_NETWORK
    assert "ports" not in kwargs  # an internal network cannot publish ports
    assert "extra_hosts" not in kwargs
    env = kwargs["environment"]
    assert env["HTTPS_PROXY"] == "http://codefactory-egress-abc:3128"  # the spec cannot point it elsewhere
    assert env["http_proxy"] == "http://codefactory-egress-abc:3128"
    assert (
        env["FOO"] == "bar"
        and "SESSION_API_KEY" not in env
        and env["OH_SESSION_API_KEY_HASHES_0"].startswith("sha256:")
    )
    # hardening is the same as in open mode
    assert kwargs["cap_drop"] == ["ALL"] and kwargs["security_opt"] == ["no-new-privileges"]


def test_allowlist_mode_needs_a_proxy() -> None:
    with pytest.raises(SandboxError) as info:
        build_run_kwargs(allowlist_spec("pypi.org"), labels={}, session_key="k", name="n")
    assert info.value.code == "egress_proxy_missing"


# ------------------------------------------------------------------------------------------------ egress manager


def fake() -> tuple[FakeClient, docker.DockerClient]:
    client = FakeClient()
    client.images.labels[EGRESS_IMAGE] = {}
    return client, cast(docker.DockerClient, client)


def test_ensure_creates_network_and_proxy_once() -> None:
    client, docker_client = fake()
    egress = EgressManager()
    url = egress.ensure(docker_client, ["pypi.org", "*.github.com"])
    name = egress.proxy_name(["*.github.com", "pypi.org"])
    assert url == f"http://{name}:3128"

    created = client.networks.created
    assert len(created) == 1
    assert created[0]["name"] == SANDBOX_NETWORK and created[0]["internal"] is True
    assert created[0]["labels"][LABEL_COMPONENT] == "sandbox-network"

    proxy = client.containers.get(name)
    run = proxy.run_kwargs
    assert run["network"] == "bridge"  # the outside leg
    assert run["environment"]["ALLOW_HOSTS"] == "*.github.com,pypi.org"
    assert run["read_only"] is True and run["cap_drop"] == ["ALL"] and run["security_opt"] == ["no-new-privileges"]
    assert run["labels"][LABEL_COMPONENT] == "egress-proxy"
    assert run["extra_hosts"] == {"host.docker.internal": "host-gateway"}
    assert "ports" not in run  # nothing published on the host
    assert client.networks.by_name[SANDBOX_NETWORK].connected == [(name, [name])]

    # again: nothing new
    assert egress.ensure(docker_client, ["*.github.com", "pypi.org"]) == url
    assert len(client.networks.created) == 1
    assert len([c for c in client.containers.by_id.values() if not c.removed]) == 1


def test_a_different_allowlist_gets_its_own_proxy() -> None:
    client, docker_client = fake()
    egress = EgressManager()
    a = egress.ensure(docker_client, ["pypi.org"])
    b = egress.ensure(docker_client, ["registry.npmjs.org"])
    assert a != b
    assert len(client.containers.by_id) == 2


def test_a_stopped_proxy_is_replaced() -> None:
    client, docker_client = fake()
    egress = EgressManager()
    egress.ensure(docker_client, ["pypi.org"])
    old = client.containers.get(egress.proxy_name(["pypi.org"]))
    old.status = "exited"
    egress.ensure(docker_client, ["pypi.org"])
    assert old.removed
    assert client.containers.get(egress.proxy_name(["pypi.org"])).status == "running"


def test_missing_egress_image_is_reported() -> None:
    client = FakeClient()
    with pytest.raises(SandboxError) as info:
        EgressManager().ensure(cast(docker.DockerClient, client), ["pypi.org"])
    assert info.value.code == "image_not_found"
    assert "egress-proxy/build.sh" in info.value.message


def test_an_egress_image_from_before_ports_is_reported_not_used(monkeypatch: pytest.MonkeyPatch) -> None:
    """It would read "host:8790" as a name nothing has: every model call refused, with no reason to see."""
    client, docker_client = fake()
    monkeypatch.setattr("codefactory.sandbox.network.READY_MARKER", b"egress proxy v3 on")
    monkeypatch.setattr("codefactory.sandbox.network.OLD_MARKER", b"egress proxy v2 on")
    with pytest.raises(SandboxError) as info:
        EgressManager().ensure(docker_client, ["pypi.org"])
    assert info.value.code == "egress_proxy_old" and "egress-proxy/build.sh" in info.value.message
    assert all(c.removed for c in client.containers.by_id.values())


def test_invalid_allowlist_creates_nothing() -> None:
    client, docker_client = fake()
    with pytest.raises(SandboxError):
        EgressManager().ensure(docker_client, ["https://pypi.org"])
    assert client.networks.created == [] and client.containers.by_id == {}


def test_teardown_removes_only_its_own() -> None:
    client, docker_client = fake()
    mine = EgressManager(labels={"codefactory.test": "t1"}, name_prefix="cf-test-egress-", network="cf-test-net")
    mine.ensure(docker_client, ["pypi.org"])
    other = EgressManager()
    other.ensure(docker_client, ["pypi.org"])
    mine.teardown(docker_client)
    assert client.containers.get(other.proxy_name(["pypi.org"])).removed is False
    assert client.networks.by_name["cf-test-net"].removed
    assert not client.networks.by_name[SANDBOX_NETWORK].removed


# ------------------------------------------------------------------------------------------------ provider


async def test_provider_creates_an_allowlist_sandbox() -> None:
    client, docker_client = fake()

    def ready(url: str) -> int:
        return 200

    provider = DockerSandboxProvider(client_factory=lambda: docker_client, probe=ready)
    handle = await provider.create(allowlist_spec("pypi.org"), owner="o", task_id="t")
    container = client.containers.get(handle.id)
    assert container.run_kwargs["network"] == SANDBOX_NETWORK
    assert "ports" not in container.run_kwargs
    proxy_name = EgressManager().proxy_name(["pypi.org"])
    assert container.run_kwargs["environment"]["HTTP_PROXY"] == f"http://{proxy_name}:3128"
    ip = container.networks[SANDBOX_NETWORK]
    assert handle.url == f"http://{ip}:8000"  # reached over the internal network
    infos = await provider.list(owner="o")
    assert [i.url for i in infos] == [handle.url]


async def test_provider_open_mode_never_touches_networks() -> None:
    client, docker_client = fake()
    provider = DockerSandboxProvider(client_factory=lambda: docker_client)
    handle = await provider.create(SandboxSpec(image="codefactory-sandbox:local"), owner="o", task_id="t")
    assert handle.url == "http://127.0.0.1:49999"
    assert client.networks.created == []


async def test_provider_reports_egress_failures_as_sandbox_errors() -> None:
    client = FakeClient()  # no egress image
    provider = DockerSandboxProvider(client_factory=lambda: cast(docker.DockerClient, client))
    with pytest.raises(SandboxError) as info:
        await provider.create(allowlist_spec("pypi.org"), owner="o", task_id="t")
    assert info.value.code == "image_not_found"
    assert client.containers.by_id == {}


def test_a_proxy_that_dies_at_start_is_removed_and_reported() -> None:
    client, docker_client = fake()
    client.containers.next_status = "exited"
    with pytest.raises(SandboxError) as info:
        EgressManager().ensure(docker_client, ["pypi.org"])
    assert info.value.code == "egress_proxy_failed"
    assert all(c.removed for c in client.containers.by_id.values())
