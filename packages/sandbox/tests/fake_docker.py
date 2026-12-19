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
    host_port: str | None = "49999"
    log_bytes: bytes = b""
    removed: bool = False
    remove_error: Exception | None = None
    run_kwargs: dict[str, Any] = field(default_factory=dict)

    @property
    def attrs(self) -> dict[str, Any]:
        ports = {"8000/tcp": [{"HostIp": "127.0.0.1", "HostPort": self.host_port}]} if self.host_port else {}
        return {
            "Id": self.id,
            "Config": {"Labels": self.labels, "Image": self.run_kwargs.get("image", "img")},
            "State": {"Status": self.status},
            "NetworkSettings": {"Ports": ports},
        }

    def reload(self) -> None:
        if self.removed:
            raise docker.errors.NotFound("gone")

    def remove(self, force: bool = False) -> None:
        if self.remove_error is not None:
            raise self.remove_error
        self.removed = True

    def logs(self, stdout: bool = True, stderr: bool = True, tail: int = 200) -> bytes:
        return b"\n".join(self.log_bytes.splitlines()[-tail:])


class FakeContainers:
    def __init__(self, client: FakeClient) -> None:
        self.client = client
        self.by_id: dict[str, FakeContainer] = {}
        self.run_error: Exception | None = None
        self.next_status = "running"
        self.next_logs = b""

    def run(self, **kwargs: Any) -> FakeContainer:
        if self.run_error is not None:
            raise self.run_error
        cid = f"c{len(self.by_id) + 1:063d}"
        container = FakeContainer(
            id=cid, labels=dict(kwargs["labels"]), status=self.next_status, log_bytes=self.next_logs, run_kwargs=kwargs
        )
        self.by_id[cid] = container
        return container

    def get(self, cid: str) -> FakeContainer:
        found = self.by_id.get(cid)
        if found is None or found.removed:
            raise docker.errors.NotFound("no such container")
        return found

    def list(self, all: bool = False, filters: dict[str, list[str]] | None = None) -> list[FakeContainer]:
        wanted = dict(item.split("=", 1) for item in (filters or {}).get("label", []))
        matches: list[FakeContainer] = []
        for container in self.by_id.values():
            if not container.removed and not any(container.labels.get(k) != v for k, v in wanted.items()):
                matches.append(container)
        return matches


class FakeImages:
    def __init__(self) -> None:
        self.labels: dict[str, dict[str, str]] = {}

    def get(self, name: str) -> SimpleNamespace:
        if name not in self.labels:
            raise docker.errors.ImageNotFound("no such image")
        return SimpleNamespace(labels=self.labels[name])


class FakeClient:
    def __init__(self) -> None:
        self.containers = FakeContainers(self)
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
