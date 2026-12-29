"""A small stand-in for the docker SDK client, enough for DockerSandboxProvider's unit tests."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import docker.errors


@dataclass
class FakeContainer:
    id: str
    labels: dict[str, str]
    status: str = "running"
    oom_killed: bool = False
    exit_code: int = 0
    host_port: str | None = "49999"
    live_host_port: str | None = "49998"  # 9000/tcp, cf-live's port (1.9.0), when run() published it
    log_bytes: bytes = b""
    removed: bool = False
    remove_error: Exception | None = None
    run_kwargs: dict[str, Any] = field(default_factory=dict)
    # network name → IP address; filled from run(network=...) and FakeNetwork.connect
    networks: dict[str, str] = field(default_factory=dict)

    @property
    def name(self) -> str:
        return str(self.run_kwargs.get("name", self.id))

    @property
    def attrs(self) -> dict[str, Any]:
        ports = {"8000/tcp": [{"HostIp": "127.0.0.1", "HostPort": self.host_port}]} if self.host_port else {}
        if self.live_host_port and "9000/tcp" in (self.run_kwargs.get("ports") or {}):
            ports["9000/tcp"] = [{"HostIp": "127.0.0.1", "HostPort": self.live_host_port}]
        return {
            "Id": self.id,
            "Config": {"Labels": self.labels, "Image": self.run_kwargs.get("image", "img")},
            "State": {"Status": self.status, "OOMKilled": self.oom_killed, "ExitCode": self.exit_code},
            "NetworkSettings": {"Ports": ports, "Networks": {n: {"IPAddress": ip} for n, ip in self.networks.items()}},
        }

    def reload(self) -> None:
        if self.removed:
            raise docker.errors.NotFound("gone")

    def remove(self, force: bool = False) -> None:
        if self.remove_error is not None:
            raise self.remove_error
        self.removed = True

    def logs(self, stdout: bool = True, stderr: bool = True, tail: int | str = 200) -> bytes:
        return b"\n".join(self.log_bytes.splitlines()[-int(tail) :])


class FakeHelper:
    """A helper container that already exited."""

    def __init__(self, code: int, printed: bytes = b"iptables: not found") -> None:
        self.code = code
        self.printed = printed

    def wait(self, timeout: float | None = None) -> dict[str, int]:
        return {"StatusCode": self.code}

    def logs(self, tail: int = 0, stdout: bool = True, stderr: bool = True) -> bytes:
        return self.printed


class FakeApi:
    def __init__(self, containers: FakeContainers) -> None:
        self._made = containers
        self.sizes: dict[str, int] = {}  # SizeRw by container id

    def containers(self, all: bool = False, size: bool = False, filters: Any = None) -> list[dict[str, Any]]:
        assert all and size and filters["label"] == "codefactory.managed=true"
        found = self._made.by_id.get(filters["id"])
        if found is None or found.removed:
            return []
        volumes = found.run_kwargs.get("volumes") or {}
        return [
            {
                "Id": found.id,
                "Image": found.run_kwargs.get("image"),
                "SizeRw": self.sizes.get(found.id, 0),
                "Mounts": [{"Type": "volume", "Name": n, "Destination": v["bind"]} for n, v in volumes.items()],
            }
        ]

    def remove_container(self, name: str, force: bool = False) -> None:
        self._made.helpers.discard(name)


class FakeContainers:
    def __init__(self, client: FakeClient) -> None:
        self.client = client
        self.by_id: dict[str, FakeContainer] = {}
        self.run_error: Exception | None = None
        self.firewalls: list[dict[str, Any]] = []  # the helpers that set a sandbox's network rules
        self.firewall_error: Exception | None = None
        self.helpers: set[str] = set()  # helper containers not removed yet
        self.firewall_exit = 0
        self.measured: list[dict[str, Any]] = []
        self.du_prints = b"4096\t/opt/cf-cache\n"
        self.next_status = "running"
        self.next_logs = b""

    def run(self, **kwargs: Any) -> Any:
        if str(kwargs.get("network_mode", "")).startswith("container:"):  # the firewall helper (D-45): runs and exits
            self.firewalls.append(kwargs)
            self.helpers.add(str(kwargs["name"]))
            if self.firewall_error is not None:
                raise self.firewall_error
            return FakeHelper(self.firewall_exit)
        if kwargs.get("entrypoint") == ["du"]:  # measures a package cache (D-46)
            self.measured.append(kwargs)
            self.helpers.add(str(kwargs["name"]))
            return FakeHelper(0, self.du_prints)
        if self.run_error is not None:
            raise self.run_error
        name = kwargs.get("name")
        if name is not None and any(c.name == name and not c.removed for c in self.by_id.values()):
            raise api_error(409, "name in use")
        cid = f"c{len(self.by_id) + 1:063d}"
        # Docker publishes no ports on an internal network.
        internal = kwargs.get("network") in self.client.networks.by_name and "ports" not in kwargs
        container = FakeContainer(
            id=cid,
            labels=dict(kwargs["labels"]),
            status=self.next_status,
            log_bytes=self.next_logs,
            run_kwargs=kwargs,
            host_port=None if internal else "49999",
        )
        if kwargs.get("environment", {}).get("ALLOW_HOSTS") is not None:
            container.log_bytes = b"egress proxy v3 on :3128"
        if kwargs.get("network"):
            container.networks[str(kwargs["network"])] = f"10.0.0.{len(self.by_id) + 2}"
        self.by_id[cid] = container
        return container

    def get(self, cid: str) -> FakeContainer:
        found = self.by_id.get(cid) or next((c for c in self.by_id.values() if c.name == cid and not c.removed), None)
        if found is None or found.removed:
            raise docker.errors.NotFound("no such container")
        return found

    def list(
        self, all: bool = False, filters: dict[str, list[str]] | None = None, ignore_removed: bool = False
    ) -> list[FakeContainer]:
        wanted = dict(item.split("=", 1) for item in (filters or {}).get("label", []))
        matches: list[FakeContainer] = []
        for container in self.by_id.values():
            if not container.removed and not any(container.labels.get(k) != v for k, v in wanted.items()):
                matches.append(container)
        return matches


@dataclass
class FakeNetwork:
    name: str
    kwargs: dict[str, Any]
    connected: list[tuple[str, list[str]]] = field(default_factory=list)
    removed: bool = False

    @property
    def attrs(self) -> dict[str, Any]:
        return {"Name": self.name, "Labels": self.kwargs.get("labels", {}), "Internal": self.kwargs.get("internal")}

    def connect(self, container: FakeContainer, aliases: list[str] | None = None) -> None:
        self.connected.append((container.name, list(aliases or [])))
        container.networks[self.name] = f"10.1.0.{len(self.connected) + 1}"

    def remove(self) -> None:
        self.removed = True


class FakeNetworks:
    def __init__(self) -> None:
        self.by_name: dict[str, FakeNetwork] = {}
        self.created: list[dict[str, Any]] = []

    def list(self, names: list[str] | None = None) -> list[FakeNetwork]:
        found = [n for n in self.by_name.values() if not n.removed]
        return [n for n in found if names is None or n.name in names]

    def create(self, name: str, **kwargs: Any) -> FakeNetwork:
        if name in self.by_name and not self.by_name[name].removed:
            raise api_error(409, "network exists")
        self.created.append({"name": name, **kwargs})
        network = FakeNetwork(name=name, kwargs=kwargs)
        self.by_name[name] = network
        return network

    def get(self, name: str) -> FakeNetwork:
        found = self.by_name.get(name)
        if found is None or found.removed:
            raise docker.errors.NotFound("no such network")
        return found


class FakeImages:
    def __init__(self) -> None:
        self.labels: dict[str, dict[str, str]] = {}

    def get(self, name: str) -> SimpleNamespace:
        if name not in self.labels:
            raise docker.errors.ImageNotFound("no such image")
        return SimpleNamespace(labels=self.labels[name])


class FakeVolume:
    def __init__(self, name: str, labels: dict[str, str]) -> None:
        self.name = name
        self.attrs: dict[str, Any] = {"Labels": labels, "CreatedAt": "2026-07-12T10:00:00Z"}
        self.in_use = False
        self.volumes: dict[str, FakeVolume] | None = None

    def remove(self) -> None:
        if self.in_use:
            raise api_error(409, "volume is in use")
        assert self.volumes is not None
        del self.volumes[self.name]


class FakeVolumes:
    def __init__(self) -> None:
        self.by_name: dict[str, FakeVolume] = {}

    def get(self, name: str) -> FakeVolume:
        if name not in self.by_name:
            raise docker.errors.NotFound("no such volume")
        return self.by_name[name]

    def create(self, name: str, labels: dict[str, str] | None = None) -> FakeVolume:
        self.by_name.setdefault(name, FakeVolume(name, dict(labels or {}))).volumes = self.by_name
        return self.by_name[name]

    def list(self, filters: dict[str, str] | None = None) -> list[FakeVolume]:
        key, value = (filters or {})["label"].split("=", 1)
        return [v for v in self.by_name.values() if v.attrs["Labels"].get(key) == value]


class FakeClient:
    def __init__(self) -> None:
        self.volumes = FakeVolumes()
        self.networks = FakeNetworks()
        self.containers = FakeContainers(self)
        self.api = FakeApi(self.containers)
        self.images = FakeImages()
        self.images.labels["codefactory-sandbox:local"] = {}  # the image the tests' specs use is "built"
        self.closed = False
        self.version_error: Exception | None = None

    def ping(self) -> bool:
        return True

    def version(self) -> dict[str, str]:
        if self.version_error is not None:
            raise self.version_error
        return {"Version": "29.9.3"}

    def close(self) -> None:
        self.closed = True


def api_error(status: int, explanation: str = "boom") -> docker.errors.APIError:
    return docker.errors.APIError("error", response=SimpleNamespace(status_code=status), explanation=explanation)  # type: ignore[arg-type]
