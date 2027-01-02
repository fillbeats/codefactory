"""DockerSandboxProvider against a fake Docker client: no daemon needed."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import docker
import docker.errors
import pytest
import requests
from pydantic import ValidationError

from codefactory.contracts import SandboxSpec
from codefactory.core import SandboxError
from codefactory.core.testing import FakeClock
from codefactory.sandbox import (
    LABEL_EXPIRES_AT,
    LABEL_MANAGED,
    LABEL_OWNER,
    LABEL_TASK_ID,
    SANDBOX_NETWORK,
    DockerSandboxProvider,
)
from codefactory.sandbox.base import DiskUse
from codefactory.sandbox.docker_provider import build_run_kwargs, info_from_attrs, session_key_hash

from .fake_docker import FakeClient, FakeContainer, FakeHelper, api_error

START = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)


class Probe:
    """Answers /ready with the given statuses in turn (the last one repeats); /server_info with 200."""

    def __init__(self, *ready: int | None, server_info: int | None = 200) -> None:
        self.ready = list(ready) or [200]
        self.server_info = server_info
        self.urls: list[str] = []

    def __call__(self, url: str) -> int | None:
        self.urls.append(url)
        if url.endswith("/server_info"):
            return self.server_info
        return self.ready.pop(0) if len(self.ready) > 1 else self.ready[0]


def make(probe: Probe | None = None) -> tuple[DockerSandboxProvider, FakeClient, FakeClock]:
    client = FakeClient()
    clock = FakeClock(START)

    async def sleep(seconds: float) -> None:
        clock.advance(seconds)

    provider = DockerSandboxProvider(
        client_factory=lambda: cast(docker.DockerClient, client), clock=clock, probe=probe or Probe(), sleep=sleep
    )
    return provider, client, clock


def spec(**changes: object) -> SandboxSpec:
    return SandboxSpec.model_validate({"image": "codefactory-sandbox:local", **changes})


# ------------------------------------------------------------------------------------------------------------ create


async def test_create_hardens_the_container_and_returns_a_handle() -> None:
    provider, client, _ = make()
    handle = await provider.create(spec(ttl_seconds=600), owner="alice", task_id="task-1")

    container = client.containers.by_id[handle.id]
    kwargs = container.run_kwargs
    assert kwargs["auto_remove"] is True
    assert kwargs["cap_drop"] == ["ALL"]
    assert kwargs["security_opt"] == ["no-new-privileges"]
    assert kwargs["mem_limit"] == kwargs["memswap_limit"] == "4096m"
    assert kwargs["nano_cpus"] == 2_000_000_000
    assert kwargs["pids_limit"] == 1024
    # The live port (cf-live, 1.9.0) is published on loopback only, like the agent-server's.
    assert kwargs["ports"] == {"8000/tcp": ("127.0.0.1", 0), "9000/tcp": ("127.0.0.1", 0)}
    assert kwargs["ulimits"][0]["Name"] == "nofile"
    assert kwargs["ulimits"][0]["Soft"] == kwargs["ulimits"][0]["Hard"] == 65536
    # No single file over the disk limit, and what it prints is kept by Docker only up to 20 MB (D-46).
    assert kwargs["ulimits"][1] == {"Name": "fsize", "Soft": 20480 * 1024**2, "Hard": 20480 * 1024**2}
    assert kwargs["log_config"] == {"Type": "local", "Config": {"max-size": "10m", "max-file": "2"}}

    assert handle.provider == "docker"
    assert handle.url == "http://127.0.0.1:49999"
    assert handle.created_at == START
    assert handle.expires_at == START + timedelta(seconds=600)
    # Only the key's hash enters the sandbox (harness eval F2); the handle keeps the key for the runner.
    assert "SESSION_API_KEY" not in kwargs["environment"]
    assert kwargs["environment"]["OH_SESSION_API_KEY_HASHES_0"] == session_key_hash(
        handle.session_key.get_secret_value()
    )
    assert handle.session_key.get_secret_value() not in str(kwargs)
    assert len(handle.session_key.get_secret_value()) >= 40
    assert handle.session_key.get_secret_value() not in repr(handle)


async def test_labels_are_set_and_cannot_be_overridden_by_the_spec() -> None:
    provider, client, _ = make()
    handle = await provider.create(
        spec(labels={"team": "x", LABEL_MANAGED: "false", LABEL_OWNER: "mallory"}), owner="alice", task_id="t-1"
    )
    labels = client.containers.by_id[handle.id].labels
    assert labels["team"] == "x"
    assert labels[LABEL_MANAGED] == "true"
    assert labels[LABEL_OWNER] == "alice"
    assert labels[LABEL_TASK_ID] == "t-1"
    assert datetime.fromisoformat(labels[LABEL_EXPIRES_AT]) == START + timedelta(seconds=3600)


def test_environment_defaults_and_overrides() -> None:
    kwargs = build_run_kwargs(spec(env={"FOO": "1"}), labels={}, session_key="k", name="n")
    assert kwargs["environment"] == {
        "OH_ENABLE_VSCODE": "false",
        "FOO": "1",
        "OH_SESSION_API_KEY_HASHES_0": session_key_hash("k"),
    }
    kwargs = build_run_kwargs(
        spec(env={"OH_ENABLE_VSCODE": "true", "SESSION_API_KEY": "x", "OH_SESSION_API_KEYS_0": "y"}),
        labels={},
        session_key="k",
        name="n",
    )
    assert "SESSION_API_KEY" not in kwargs["environment"] and "OH_SESSION_API_KEYS_0" not in kwargs["environment"]
    assert kwargs["environment"]["OH_ENABLE_VSCODE"] == "true"
    assert kwargs["environment"]["OH_SESSION_API_KEY_HASHES_0"] == session_key_hash("k")


async def test_missing_image_is_a_clear_error() -> None:
    provider, client, _ = make()
    client.containers.run_error = docker.errors.ImageNotFound("nope")
    with pytest.raises(SandboxError) as caught:
        await provider.create(spec(), owner="a", task_id="t")
    assert caught.value.code == "image_not_found"
    assert "sandbox-image/build.sh" in caught.value.message


async def test_missing_image_is_never_pulled() -> None:
    provider, client, _ = make()
    del client.images.labels["codefactory-sandbox:local"]
    with pytest.raises(SandboxError) as caught:
        await provider.create(spec(), owner="a", task_id="t")
    assert caught.value.code == "image_not_found"
    assert client.containers.by_id == {}  # containers.run (which would pull) was not called


async def test_failed_start_removes_the_created_container() -> None:
    provider, client, _ = make()
    created = FakeContainer(
        id="c-created", labels={LABEL_MANAGED: "true"}, status="created", log_bytes=b"", run_kwargs={}
    )
    client.containers.by_id["c-created"] = created

    def run(**kwargs: Any) -> FakeContainer:
        client.containers.by_id[kwargs["name"]] = created  # Docker created it under its name, then start failed
        raise api_error(500, "port is already allocated")

    client.containers.run = run  # type: ignore[method-assign]
    with pytest.raises(SandboxError) as caught:
        await provider.create(spec(), owner="a", task_id="t")
    assert caught.value.code == "sandbox_create_failed"
    assert created.removed


async def test_abandoned_create_removes_its_container_from_the_worker_thread() -> None:
    import threading

    provider, client, _ = make()
    gate = threading.Event()
    real_run = client.containers.run

    def slow_run(**kwargs: Any) -> FakeContainer:
        gate.wait(5)
        return real_run(**kwargs)

    client.containers.run = slow_run  # type: ignore[method-assign]
    task = asyncio.ensure_future(provider.create(spec(), owner="a", task_id="t"))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    gate.set()  # the thread now creates the container, sees it was abandoned, and removes it
    for _ in range(100):
        if client.containers.by_id and all(c.removed for c in client.containers.by_id.values()):
            break
        await asyncio.sleep(0.02)
    assert client.containers.by_id and all(c.removed for c in client.containers.by_id.values())


async def test_api_error_on_create() -> None:
    provider, client, _ = make()
    client.containers.run_error = api_error(500, "no space left")
    with pytest.raises(SandboxError) as caught:
        await provider.create(spec(), owner="a", task_id="t")
    assert caught.value.code == "sandbox_create_failed"
    assert "no space left" in caught.value.message


async def test_unpublished_port_removes_the_container(monkeypatch: pytest.MonkeyPatch) -> None:
    provider, client, _ = make()
    original_run = client.containers.run

    def run_without_port(**kwargs: object) -> FakeContainer:
        container = original_run(**kwargs)
        if not isinstance(container, FakeContainer):
            return container  # the firewall helper
        container.host_port = None
        return container

    client.containers.run = run_without_port  # type: ignore[method-assign]
    monkeypatch.setattr("codefactory.sandbox.docker_provider.PORT_POLL_S", 0)
    monkeypatch.setattr("codefactory.sandbox.docker_provider.PORT_WAIT_S", 0)
    with pytest.raises(SandboxError) as caught:
        await provider.create(spec(), owner="a", task_id="t")
    assert caught.value.code == "sandbox_create_failed"
    assert len(client.containers.by_id) == 2  # tried once more with a new container
    assert all(c.removed for c in client.containers.by_id.values())


async def test_a_port_docker_never_published_is_retried_once_with_a_new_container(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Harness run 2026-12-24 (P4): Docker Desktop answered each inspect in about 3 s and never showed the published
    port; after 20 attempts the task failed with sandbox_create_failed while the next sandbox started fine."""
    provider, client, _ = make()
    original_run = client.containers.run
    calls: list[str] = []

    def first_without_port(**kwargs: object) -> FakeContainer:
        container = original_run(**kwargs)
        if not isinstance(container, FakeContainer):
            return container  # the firewall helper
        calls.append(container.id)
        if len(calls) == 1:
            container.host_port = None
        return container

    client.containers.run = first_without_port  # type: ignore[method-assign]
    monkeypatch.setattr("codefactory.sandbox.docker_provider.PORT_POLL_S", 0)
    monkeypatch.setattr("codefactory.sandbox.docker_provider.PORT_WAIT_S", 0)
    handle = await provider.create(spec(), owner="a", task_id="t")
    assert handle.url == "http://127.0.0.1:49999"
    assert len(calls) == 2
    assert client.containers.by_id[calls[0]].removed and not client.containers.by_id[calls[1]].removed


async def test_a_container_that_exited_is_reported_as_exited_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    provider, client, _ = make()
    original_run = client.containers.run

    def exits(**kwargs: object) -> FakeContainer:
        container = original_run(**kwargs)
        if not isinstance(container, FakeContainer):
            return container  # the firewall helper
        container.host_port = None
        container.status = "exited"
        return container

    client.containers.run = exits  # type: ignore[method-assign]
    monkeypatch.setattr("codefactory.sandbox.docker_provider.PORT_POLL_S", 0)
    with pytest.raises(SandboxError) as caught:
        await provider.create(spec(), owner="a", task_id="t")
    assert caught.value.code == "sandbox_exited"
    assert len(client.containers.by_id) == 1
    assert all(c.removed for c in client.containers.by_id.values())


# ------------------------------------------------------------------------------------------------------------ ready


async def test_wait_ready_polls_until_ready() -> None:
    probe = Probe(503, None, 200)
    provider, _, _ = make(probe)
    handle = await provider.create(spec(), owner="a", task_id="t")
    await provider.wait_ready(handle, timeout_s=30)
    assert [u.rsplit("/", 1)[1] for u in probe.urls] == ["ready", "ready", "ready", "server_info"]


async def test_wait_ready_asks_again_soon_so_a_ready_sandbox_is_not_left_waiting() -> None:
    slept: list[float] = []
    provider, _, clock = make(Probe(*[503] * 12, 200))

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        clock.advance(seconds)

    provider._sleep = sleep  # pyright: ignore[reportPrivateUsage]
    handle = await provider.create(spec(), owner="a", task_id="t")
    await provider.wait_ready(handle, timeout_s=30)
    assert slept == [0.1, 0.2] + [0.25] * 10


async def test_wait_ready_timeout_destroys_and_reports_redacted_logs() -> None:
    probe = Probe(503)
    provider, client, _ = make(probe)
    handle = await provider.create(spec(), owner="a", task_id="t")
    container = client.containers.by_id[handle.id]
    key = handle.session_key.get_secret_value()
    container.log_bytes = (
        f"booting\nkey is {key}\nAuthorization: Bearer abcdefghijklmnopqrstuvwxyz123456\nstill booting".encode()
    )
    with pytest.raises(SandboxError) as caught:
        await provider.wait_ready(handle, timeout_s=30)
    error = caught.value
    assert error.code == "sandbox_not_ready"
    assert "still booting" in error.message
    assert key not in error.message
    assert "abcdefghijklmnopqrstuvwxyz123456" not in error.message
    assert container.removed


async def test_wait_ready_fails_fast_when_the_container_stopped() -> None:
    provider, client, _ = make(Probe(None))
    handle = await provider.create(spec(), owner="a", task_id="t")
    client.containers.by_id[handle.id].status = "exited"
    with pytest.raises(SandboxError, match="stopped"):
        await provider.wait_ready(handle, timeout_s=600)


async def test_wait_ready_needs_server_info() -> None:
    provider, client, _ = make(Probe(200, server_info=None))
    handle = await provider.create(spec(), owner="a", task_id="t")
    with pytest.raises(SandboxError) as caught:
        await provider.wait_ready(handle)
    assert caught.value.code == "sandbox_not_ready"
    assert client.containers.by_id[handle.id].removed


# ------------------------------------------------------------------------------------------------------------ destroy


async def test_destroy_is_idempotent() -> None:
    provider, client, _ = make()
    handle = await provider.create(spec(), owner="a", task_id="t")
    await provider.destroy(handle.id)
    assert client.containers.by_id[handle.id].removed
    await provider.destroy(handle.id)
    await provider.destroy("never-existed")


async def test_destroy_ignores_removal_in_progress() -> None:
    provider, client, _ = make()
    handle = await provider.create(spec(), owner="a", task_id="t")
    client.containers.by_id[handle.id].remove_error = api_error(409, "removal in progress")
    await provider.destroy(handle.id)


async def test_destroy_reports_other_api_errors() -> None:
    provider, client, _ = make()
    handle = await provider.create(spec(), owner="a", task_id="t")
    client.containers.by_id[handle.id].remove_error = api_error(500)
    with pytest.raises(SandboxError) as caught:
        await provider.destroy(handle.id)
    assert caught.value.code == "sandbox_destroy_failed"


async def test_destroy_never_touches_other_containers() -> None:
    provider, client, _ = make()
    stranger = FakeContainer(id="stranger", labels={"app": "db"})
    client.containers.by_id["stranger"] = stranger
    await provider.destroy("stranger")
    assert not stranger.removed
    with pytest.raises(SandboxError, match="does not exist"):
        await provider.logs("stranger")


# ------------------------------------------------------------------------------------------------------------ list


async def test_list_filters_by_owner_and_parses_labels() -> None:
    provider, client, clock = make()
    first = await provider.create(spec(ttl_seconds=60), owner="alice", task_id="t-1")
    clock.advance(5)
    await provider.create(spec(), owner="bob", task_id="t-2")
    client.containers.by_id["stranger"] = FakeContainer(id="stranger", labels={"app": "db"})

    everything = await provider.list()
    assert [i.task_id for i in everything] == ["t-1", "t-2"]
    mine = await provider.list(owner="alice")
    assert [i.id for i in mine] == [first.id]
    info = mine[0]
    assert info.url == "http://127.0.0.1:49999"
    assert info.expires_at == START + timedelta(seconds=60)
    assert not info.is_expired(START)
    assert info.is_expired(START + timedelta(seconds=61))


def test_info_from_attrs_tolerates_missing_and_bad_labels() -> None:
    info = info_from_attrs({"Id": "x", "Config": {"Labels": {LABEL_EXPIRES_AT: "soon"}}, "State": {"Status": "exited"}})
    assert info.expires_at is None
    assert info.owner is None
    assert info.url is None
    assert not info.is_expired(START)


# ------------------------------------------------------------------------------------------------- logs, doctor


async def test_logs_are_tailed_and_redacted() -> None:
    provider, client, _ = make()
    handle = await provider.create(spec(), owner="a", task_id="t")
    client.containers.by_id[handle.id].log_bytes = b"one\ntwo\nusing sk-supersecretvalue1234567890\nfour"
    text = await provider.logs(handle.id, tail=2)
    assert "two" not in text
    assert "supersecretvalue1234567890" not in text
    assert "four" in text


async def test_doctor_helpers() -> None:
    provider, client, _ = make()
    assert await provider.docker_version() == "29.9.3"
    client.images.labels["codefactory-sandbox:local"] = {"codefactory.agent_server_version": "1.73.1"}
    assert await provider.image_labels("codefactory-sandbox:local") == {"codefactory.agent_server_version": "1.73.1"}
    assert await provider.image_labels("missing:tag") is None


async def test_lost_connection_is_docker_unavailable() -> None:
    provider, client, _ = make()
    client.version_error = requests.exceptions.ConnectionError("refused")
    with pytest.raises(SandboxError) as caught:
        await provider.docker_version()
    assert caught.value.code == "docker_unavailable"
    assert caught.value.retryable


async def test_unreachable_daemon_surfaces_from_the_first_call_not_the_constructor() -> None:
    def no_docker() -> docker.DockerClient:
        raise SandboxError("docker_unavailable", "Docker is not reachable.")

    provider = DockerSandboxProvider(client_factory=no_docker)
    with pytest.raises(SandboxError) as caught:
        await provider.list()
    assert caught.value.code == "docker_unavailable"


async def test_close_reconnects_on_next_use() -> None:
    provider, client, _ = make()
    await provider.docker_version()
    await provider.close()
    assert client.closed
    assert await provider.docker_version() == "29.9.3"


def test_extra_hosts_only_when_asked() -> None:
    assert "extra_hosts" not in build_run_kwargs(spec(), labels={}, session_key="k", name="n")
    kwargs = build_run_kwargs(
        spec(), labels={}, session_key="k", name="n", extra_hosts={"host.docker.internal": "host-gateway"}
    )
    assert kwargs["extra_hosts"] == {"host.docker.internal": "host-gateway"}


# ------------------------------------------------------------------------------------------------------------ live port


async def test_live_url_is_the_live_port_on_loopback_or_the_sandboxs_network_address() -> None:
    provider, client, _ = make()
    handle = await provider.create(spec(), owner="w1", task_id="t1")
    assert await provider.live_url(handle.id) == "http://127.0.0.1:49998"
    container = client.containers.by_id[handle.id]
    container.host_port = container.live_host_port = None
    container.networks = {SANDBOX_NETWORK: "172.30.0.5"}  # allowlist mode: no published ports
    assert await provider.live_url(handle.id) == "http://172.30.0.5:9000"
    container.networks = {}
    assert await provider.live_url(handle.id) is None
    assert await provider.live_url("not-a-sandbox") is None


# ------------------------------------------------------------------------------------------------- package cache


async def test_a_users_package_cache_is_mounted_and_used_by_the_package_managers() -> None:
    provider, client, _ = make()
    client.images.labels["codefactory-sandbox:local"] = {"codefactory.package_cache": "1"}
    handle = await provider.create(spec(cache_volume="cf-cache-0123456789abcdef"), owner="w1", task_id="t1")
    kwargs = client.containers.by_id[handle.id].run_kwargs
    assert kwargs["volumes"] == {"cf-cache-0123456789abcdef": {"bind": "/opt/cf-cache", "mode": "rw"}}
    env = kwargs["environment"]
    assert env["npm_config_cache"] == "/opt/cf-cache/npm" and env["PIP_CACHE_DIR"] == "/opt/cf-cache/pip"
    assert env["YARN_CACHE_FOLDER"] == "/opt/cf-cache/yarn" and env["pnpm_config_store_dir"] == "/opt/cf-cache/pnpm"
    assert "npm_config_store_dir" not in env, "pnpm ignores it and npm warns about it"
    volume = client.volumes.get("cf-cache-0123456789abcdef")
    assert volume.attrs["Labels"] == {"codefactory.managed": "true", "codefactory.component": "package-cache"}
    # The next task of the same user reuses it.
    await provider.create(spec(cache_volume="cf-cache-0123456789abcdef"), owner="w1", task_id="t2")
    assert list(client.volumes.by_name) == ["cf-cache-0123456789abcdef"]


async def test_without_a_cache_nothing_is_mounted() -> None:
    provider, client, _ = make()
    handle = await provider.create(spec(), owner="w1", task_id="t1")
    kwargs = client.containers.by_id[handle.id].run_kwargs
    assert "volumes" not in kwargs and "npm_config_cache" not in kwargs["environment"]
    assert client.volumes.by_name == {}


def test_a_cache_volume_name_is_strict() -> None:
    for bad in ("cf-cache-0123", "cf-cache-0123456789ABCDEF", "/etc", "cf-cache-0123456789abcdef/../x", "home"):
        with pytest.raises(ValidationError):
            spec(cache_volume=bad)


async def test_an_image_without_the_cache_folder_gets_no_cache() -> None:
    """On an image built before /opt/cf-cache existed, the mount is owned by root and npm cannot write to it: every
    install would fail (seen on 2026-12-25 with the new worker on the old image). Such an image runs without a cache."""
    provider, client, _ = make()
    handle = await provider.create(spec(cache_volume="cf-cache-0123456789abcdef"), owner="w1", task_id="t1")
    kwargs = client.containers.by_id[handle.id].run_kwargs
    assert "volumes" not in kwargs
    assert not any(k in kwargs["environment"] for k in ("npm_config_cache", "PIP_CACHE_DIR", "YARN_CACHE_FOLDER"))
    assert client.volumes.by_name == {}


# ------------------------------------------------------------------------------------------------- disk use (D-46)

CACHE = "cf-cache-0123456789abcdef"


async def with_cache() -> tuple[DockerSandboxProvider, FakeClient, FakeClock, str]:
    provider, client, clock = make()
    client.images.labels["codefactory-sandbox:local"] = {"codefactory.package_cache": "1"}
    handle = await provider.create(spec(cache_volume=CACHE), owner="w1", task_id="t1")
    return provider, client, clock, handle.id


async def test_disk_use_counts_the_sandboxs_own_files_and_its_package_cache() -> None:
    provider, client, _, box = await with_cache()
    client.api.sizes[box] = 1000
    client.containers.du_prints = b"5000\t/opt/cf-cache\n"
    assert await provider.disk_used(box) == DiskUse(1000, cache=5000)
    assert await provider.disk_used(box, with_cache=False) == DiskUse(1000)
    assert len(client.containers.measured) == 1, "the cache is measured only when asked for"
    helper = client.containers.measured[0]
    assert helper["volumes"] == {CACHE: {"bind": "/opt/cf-cache", "mode": "ro"}}
    assert helper["network_mode"] == "none" and helper["read_only"] is True
    assert helper["cap_drop"] == ["ALL"] and helper["cap_add"] == ["DAC_READ_SEARCH"]
    assert client.containers.helpers == set(), "it is removed"


async def test_disk_use_of_a_sandbox_without_a_cache_or_gone() -> None:
    provider, client, _ = make()
    handle = await provider.create(spec(), owner="w1", task_id="t1")
    client.api.sizes[handle.id] = 7
    assert await provider.disk_used(handle.id) == DiskUse(7)
    await provider.destroy(handle.id)
    assert await provider.disk_used(handle.id) is None


@pytest.mark.parametrize(
    ("status", "oom_killed", "by"),
    [
        ("running", False, None),
        ("running", True, None),  # one command was killed; the agent goes on
        ("exited", True, "memory"),
        ("exited", False, "other"),
        ("dead", False, "other"),
    ],
)
async def test_what_ended_a_sandbox(status: str, oom_killed: bool, by: str | None) -> None:
    provider, client, _ = make()
    handle = await provider.create(spec(), owner="w1", task_id="t1")
    container = client.containers.by_id[handle.id]
    container.status, container.oom_killed = status, oom_killed
    assert await provider.stopped_by(handle.id) == by
    await provider.destroy(handle.id)
    assert await provider.stopped_by(handle.id) == "gone"


async def test_a_memory_kill_that_docker_notes_a_moment_later_is_still_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """Seen with a real sandbox: exited with 137, and OOMKilled still false."""
    provider, client, _ = make()
    handle = await provider.create(spec(), owner="w1", task_id="t1")
    container = client.containers.by_id[handle.id]
    container.status, container.exit_code = "exited", 137

    def later(_: float) -> None:
        container.oom_killed = True

    monkeypatch.setattr("codefactory.sandbox.docker_provider.time.sleep", later)
    assert await provider.stopped_by(handle.id) == "memory"


async def test_a_cache_that_cannot_be_measured_does_not_hide_the_sandboxs_own_files() -> None:
    """It was an error, and everybody who asked took it for "not known now": the disk limit was off for as long as the
    cache could not be measured."""
    provider, client, _, box = await with_cache()
    client.api.sizes[box] = 1000
    client.containers.du_prints = b""
    for _ in range(5):  # not a reason to stop the task either
        assert await provider.disk_used(box) == DiskUse(1000, cache=None)
    assert client.containers.helpers == set()


async def test_a_cache_with_too_many_files_to_count_is_over_every_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 0.0
    monkeypatch.setattr("codefactory.sandbox.docker_provider.time.monotonic", lambda: now)

    def slow(_self: Any, timeout: float | None = None) -> dict[str, int]:
        nonlocal now
        now += timeout or 0
        raise requests.exceptions.ConnectionError("Read timed out.")

    provider, client, _, box = await with_cache()
    client.api.sizes[box] = 1000
    measured = FakeHelper.wait
    monkeypatch.setattr(FakeHelper, "wait", slow)
    assert [(await provider.disk_used(box)) for _ in range(2)] == [DiskUse(1000)] * 2  # a busy computer, perhaps
    used = await provider.disk_used(box)
    assert used is not None and used.total > 10**15
    monkeypatch.setattr(FakeHelper, "wait", measured)
    assert await provider.disk_used(box) == DiskUse(1000, cache=4096)
    assert client.containers.helpers == set(), "each one that was too slow was stopped"


async def test_a_helper_whose_process_was_killed_ends_like_a_sandbox() -> None:
    """Docker had made the container, and nobody was there to remove it. It stayed for good, and so did the cache."""
    provider, client, _, box = await with_cache()
    client.api.sizes[box] = 1000
    await provider.disk_used(box)
    for helper in (client.containers.measured[0], client.containers.firewalls[0]):
        left = FakeContainer(id="c-left", labels=helper["labels"], status="created", log_bytes=b"", run_kwargs=helper)
        info = info_from_attrs(left.attrs)
        assert not info.is_expired(datetime.now(UTC) + timedelta(minutes=5)), "it may still be working"
        assert info.is_expired(datetime.now(UTC) + timedelta(minutes=11)) and info.owner is None
        client.containers.by_id[left.id] = left
        await provider.destroy(left.id)
        assert left.removed


async def test_docker_out_of_reach_is_not_a_cache_with_too_many_files(monkeypatch: pytest.MonkeyPatch) -> None:
    def gone(_self: Any, timeout: float | None = None) -> dict[str, int]:
        raise requests.exceptions.ConnectionError("refused")

    provider, client, _, box = await with_cache()
    client.api.sizes[box] = 1000
    monkeypatch.setattr(FakeHelper, "wait", gone)
    assert [await provider.disk_used(box) for _ in range(4)] == [DiskUse(1000)] * 4


async def test_dropping_a_cache_spares_one_in_use_and_volumes_of_others() -> None:
    provider, client, _, _ = await with_cache()
    client.volumes.get(CACHE).in_use = True
    assert await provider.drop_cache(CACHE) is False
    client.volumes.get(CACHE).in_use = False
    client.volumes.create("postgres-data", labels={"com.docker.compose.project": "shop"})
    assert await provider.drop_cache("postgres-data") is False
    assert await provider.drop_cache("no-such-volume") is False
    assert await provider.drop_cache(CACHE) is True
    assert list(client.volumes.by_name) == ["postgres-data"]


async def test_old_caches_are_dropped_young_and_used_ones_stay() -> None:
    provider, client, _ = make()
    labels = {"codefactory.managed": "true", "codefactory.component": "package-cache"}
    for name, created, used in (
        ("cf-cache-old", "2026-11-01T10:00:00Z", False),
        ("cf-cache-old-in-use", "2026-11-01T10:00:00Z", True),
        ("cf-cache-young", "2026-12-01T10:00:00+05:30", False),
        ("cf-cache-odd", "yesterday", False),
    ):
        volume = client.volumes.create(name, labels=labels)
        volume.attrs["CreatedAt"], volume.in_use = created, used
    client.volumes.create("other-old", labels={}).attrs["CreatedAt"] = "2020-01-01T00:00:00Z"
    assert await provider.drop_old_caches() == ["cf-cache-old"]
    assert sorted(client.volumes.by_name) == ["cf-cache-odd", "cf-cache-old-in-use", "cf-cache-young", "other-old"]
