"""A small in-memory Kubernetes API server for ``httpx.MockTransport``: enough REST for the sandbox driver.

It stores the exact objects it receives, assigns uids, applies JSON merge patches, filters lists by label selector,
garbage-collects dependents of a deleted Pod by owner reference, and records every request (method, kind, name,
body) so tests can check what the driver sent and that it stays inside the RBAC Role.
"""

from __future__ import annotations

import copy
import json
import re
import uuid
from dataclasses import dataclass, field
from typing import Any, cast

import httpx

_PATH = re.compile(
    r"^/(?:api/v1|apis/(?P<group>networking\.k8s\.io)/v1)/namespaces/(?P<ns>[^/]+)/"
    r"(?P<kind>pods|secrets|services|networkpolicies)(?:/(?P<name>[^/]+)(?:/(?P<sub>log))?)?$"
)
_GROUPS = {"pods": None, "secrets": None, "services": None, "networkpolicies": "networking.k8s.io"}


@dataclass
class Call:
    method: str
    kind: str
    name: str | None
    sub: str | None
    params: dict[str, str]
    body: dict[str, Any] | None
    content_type: str | None
    authorization: str | None


def merge_patch(target: Any, patch: Any) -> Any:
    """RFC 7386 JSON merge patch."""
    if not isinstance(patch, dict):
        return copy.deepcopy(patch)
    result: dict[str, Any] = dict(cast(dict[str, Any], target)) if isinstance(target, dict) else {}
    for key, value in cast(dict[str, Any], patch).items():
        if value is None:
            result.pop(key, None)
        else:
            result[key] = merge_patch(result.get(key), value)
    return result


def _status(code: int, message: str, reason: str = "") -> httpx.Response:
    return httpx.Response(
        code, json={"kind": "Status", "apiVersion": "v1", "status": "Failure", "message": message, "reason": reason,
                    "code": code},
    )  # fmt: skip


@dataclass
class FakeKube:
    namespace: str = "codefactory-sandboxes"
    objects: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict[tuple[str, str], dict[str, Any]])
    calls: list[Call] = field(default_factory=list[Call])
    fail: dict[tuple[str, str], tuple[int, str]] = field(default_factory=dict[tuple[str, str], tuple[int, str]])
    """(method, kind) → (HTTP status, message) to answer instead of doing the work."""
    transport_errors: set[tuple[str, str]] = field(default_factory=set[tuple[str, str]])
    logs: dict[str, str] = field(default_factory=dict[str, str])
    not_started: set[str] = field(default_factory=set[str])
    """Pods whose log endpoint answers 400 (container waiting to start)."""
    gc: bool = True

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    # ------------------------------------------------------------------------------------------------ helpers

    def get(self, kind: str, name: str) -> dict[str, Any] | None:
        return self.objects.get((kind, name))

    def names(self, kind: str) -> list[str]:
        return sorted(name for (k, name) in self.objects if k == kind)

    def set_pod_status(self, name: str, status: dict[str, Any]) -> None:
        self.objects[("pods", name)]["status"] = status

    def mark_ready(self, name: str) -> None:
        self.set_pod_status(
            name,
            {
                "phase": "Running",
                "conditions": [{"type": "PodScheduled", "status": "True"}, {"type": "Ready", "status": "True"}],
                "containerStatuses": [{"name": "agent-server", "ready": True, "state": {"running": {}}}],
            },
        )

    def requests_of(self, method: str, kind: str) -> list[Call]:
        return [call for call in self.calls if call.method == method and call.kind == kind]

    def verbs_used(self) -> set[tuple[str, str, str]]:
        """(API group or "", resource incl. subresource, RBAC verb) for every request made."""
        verbs = {"POST": "create", "PATCH": "patch", "DELETE": "delete", "PUT": "update", "GET": "get"}
        used: set[tuple[str, str, str]] = set()
        for call in self.calls:
            resource = f"{call.kind}/{call.sub}" if call.sub else call.kind
            verb = "list" if call.method == "GET" and call.name is None else verbs[call.method]
            used.add((_GROUPS[call.kind] or "", resource, verb))
        return used

    # ------------------------------------------------------------------------------------------------ server

    def handle(self, request: httpx.Request) -> httpx.Response:
        match = _PATH.match(request.url.path)
        if match is None:
            return _status(404, f"unknown path {request.url.path}", "NotFound")
        kind, name, sub = match["kind"], match["name"], match["sub"]
        if match["ns"] != self.namespace:
            return _status(403, f"namespace {match['ns']} is forbidden", "Forbidden")
        body = json.loads(request.content) if request.content else None
        call = Call(
            method=request.method,
            kind=kind,
            name=name,
            sub=sub,
            params=dict(request.url.params),
            body=body,
            content_type=request.headers.get("content-type"),
            authorization=request.headers.get("authorization"),
        )
        self.calls.append(call)
        if (request.method, kind) in self.transport_errors:
            raise httpx.ConnectError("connection refused", request=request)
        if (request.method, kind) in self.fail:
            code, message = self.fail[(request.method, kind)]
            return _status(code, message)
        if sub == "log":
            return self._log(cast(str, name), call.params)
        if request.method == "POST":
            return self._create(kind, cast(dict[str, Any], body))
        if request.method == "GET":
            return self._list(kind, call.params) if name is None else self._get(kind, name)
        if request.method == "PATCH":
            return self._patch(kind, cast(str, name), cast(dict[str, Any], body), call.content_type)
        if request.method == "DELETE":
            return self._delete(kind, cast(str, name))
        return _status(405, "method not allowed")

    def _create(self, kind: str, body: dict[str, Any]) -> httpx.Response:
        name = body["metadata"]["name"]
        if (kind, name) in self.objects:
            return _status(409, f'{kind} "{name}" already exists', "AlreadyExists")
        stored = copy.deepcopy(body)
        stored["metadata"]["uid"] = str(uuid.uuid4())
        stored["metadata"]["creationTimestamp"] = "2026-12-20T10:00:00Z"
        if kind == "pods":
            stored["status"] = {"phase": "Pending", "conditions": [{"type": "PodScheduled", "status": "True"}]}
        self.objects[(kind, name)] = stored
        return httpx.Response(201, json=stored)

    def _get(self, kind: str, name: str) -> httpx.Response:
        found = self.objects.get((kind, name))
        if found is None:
            return _status(404, f'{kind} "{name}" not found', "NotFound")
        return httpx.Response(200, json=found)

    def _list(self, kind: str, params: dict[str, str]) -> httpx.Response:
        wanted = dict(item.split("=", 1) for item in params.get("labelSelector", "").split(",") if item)
        items = [
            obj
            for (k, _), obj in self.objects.items()
            if k == kind
            and all((obj["metadata"].get("labels") or {}).get(key) == value for key, value in wanted.items())
        ]
        return httpx.Response(200, json={"kind": "List", "items": items})

    def _patch(self, kind: str, name: str, body: dict[str, Any], content_type: str | None) -> httpx.Response:
        if content_type != "application/merge-patch+json":
            return _status(415, f"unsupported patch type {content_type}", "UnsupportedMediaType")
        found = self.objects.get((kind, name))
        if found is None:
            return _status(404, f'{kind} "{name}" not found', "NotFound")
        self.objects[(kind, name)] = merge_patch(found, body)
        return httpx.Response(200, json=self.objects[(kind, name)])

    def _delete(self, kind: str, name: str) -> httpx.Response:
        found = self.objects.pop((kind, name), None)
        if found is None:
            return _status(404, f'{kind} "{name}" not found', "NotFound")
        if kind == "pods" and self.gc:
            uid = found["metadata"]["uid"]
            for key, obj in list(self.objects.items()):
                refs = obj["metadata"].get("ownerReferences") or []
                if any(ref.get("uid") == uid and ref.get("kind") == "Pod" for ref in refs):
                    del self.objects[key]
        return httpx.Response(200, json={"kind": "Status", "status": "Success"})

    def _log(self, name: str, params: dict[str, str]) -> httpx.Response:
        if ("pods", name) not in self.objects:
            return _status(404, f'pods "{name}" not found', "NotFound")
        if name in self.not_started:
            return _status(400, f'container "agent-server" in pod "{name}" is waiting to start', "BadRequest")
        lines = self.logs.get(name, "").splitlines()
        tail = int(params.get("tailLines", "0") or 0)
        if tail:
            lines = lines[-tail:]
        return httpx.Response(200, text="\n".join(lines) + ("\n" if lines else ""))
