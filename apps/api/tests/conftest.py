"""Fixtures for the API tests: the app over a memory store, an httpx client and Superfill-style signing helpers."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from codefactory.api import StreamSettings, create_app
from codefactory.api.signing import USER_HEADER, request_message, sign, tool_message
from codefactory.contracts.tools import SIGNATURE_HEADER, TIMESTAMP_HEADER
from codefactory.core import Settings
from codefactory.core.testing import FakeClock
from codefactory.store import MemoryTaskStore

SECRET = "test-secret-not-real"  # noqa: S105 - an obviously fake test value
WRONG_SECRET = "another-fake-secret"  # noqa: S105 - an obviously fake test value


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def store(clock: FakeClock) -> MemoryTaskStore:
    return MemoryTaskStore(clock=clock)


@pytest.fixture
def settings() -> Settings:
    return Settings(_env_file=None, superfill_secret=SecretStr(SECRET), github_git_url="https://github.com")  # pyright: ignore[reportCallIssue]


@dataclass
class Superfill:
    """Signs and sends requests the way Superfill's ``remote.ts`` does."""

    client: httpx.AsyncClient
    clock: FakeClock
    secret: str = SECRET
    calls: int = 0

    def now(self) -> int:
        return int(self.clock.now().timestamp())

    async def tool(
        self,
        name: str,
        payload: dict[str, Any] | None = None,
        *,
        user: str = "user-a",
        call_id: str | None = None,
        connection_id: str | None = "conn-1",
        chat_id: str = "chat-1",
        timestamp: int | None = None,
        secret: str | None = None,
    ) -> httpx.Response:
        self.calls += 1
        body = {
            "callId": call_id or f"call-{self.calls}",
            "user": {"id": user},
            "connectionId": connection_id,
            "chatId": chat_id,
            "input": payload or {},
        }
        raw = json.dumps(body)
        stamp = self.now() if timestamp is None else timestamp
        headers = {
            "Content-Type": "application/json",
            TIMESTAMP_HEADER: str(stamp),
            SIGNATURE_HEADER: sign(secret or self.secret, stamp, tool_message(name, raw.encode())),
        }
        return await self.client.post(f"/tools/{name}", content=raw, headers=headers)

    async def ok(self, name: str, payload: dict[str, Any] | None = None, **kw: Any) -> dict[str, Any]:
        response = await self.tool(name, payload, **kw)
        assert response.status_code == 200, response.text
        result: dict[str, Any] = response.json()
        assert result["ok"] is True, result
        return result

    async def fail(self, name: str, payload: dict[str, Any] | None = None, **kw: Any) -> dict[str, Any]:
        response = await self.tool(name, payload, **kw)
        assert response.status_code == 200, response.text
        result: dict[str, Any] = response.json()
        assert result["ok"] is False, result
        return result

    def v1_headers(
        self, method: str, target: str, *, user: str = "user-a", secret: str | None = None
    ) -> dict[str, str]:
        stamp = self.now()
        return {
            USER_HEADER: user,
            TIMESTAMP_HEADER: str(stamp),
            SIGNATURE_HEADER: sign(secret or self.secret, stamp, request_message(method, target, user)),
        }

    async def get(self, target: str, *, user: str = "user-a", **headers: str) -> httpx.Response:
        return await self.client.get(target, headers={**self.v1_headers("GET", target, user=user), **headers})


@pytest.fixture
async def superfill(settings: Settings, store: MemoryTaskStore, clock: FakeClock) -> AsyncIterator[Superfill]:
    app = create_app(settings, store, clock=clock, stream=StreamSettings(poll_s=0.01, heartbeat_s=15, max_s=30))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://codefactory.test") as client:
        yield Superfill(client=client, clock=clock)
