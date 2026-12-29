"""Requests that are JSON but no conversation: the bridge says what is wrong, and never fails on them."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Any

import httpx
import pytest

from codefactory.acpmodel.app import MAX_REQUEST_BYTES, create_app
from codefactory.acpmodel.bridge import Bridge
from codefactory.acpmodel.client import PromptOutcome
from codefactory.acpmodel.protocol import request_parts


class Backend:
    """An agent that answers "fine", and keeps what it was asked."""

    accepts_images = False

    def __init__(self) -> None:
        self.asked = ""

    async def new_session(self, *, cwd: str, system_prompt: str, model: str | None) -> str:
        return "s"

    async def prompt(self, session_id: str, text: Any, *, timeout_s: float, limits: Any = None) -> PromptOutcome:
        self.asked += str(text)
        return PromptOutcome(
            text="fine", stop_reason="end_turn", input_tokens=1, output_tokens=1, cached_read_tokens=0, cost_usd=0
        )

    async def close_session(self, session_id: str) -> None:
        pass


USER: dict[str, Any] = {"role": "user", "content": "Hi"}
CALL: dict[str, Any] = {"id": "c", "function": {"name": "run", "arguments": "{}"}}


WRONG: list[tuple[dict[str, Any], str]] = [
    ({}, "messages is empty"),
    ({"messages": "x"}, "messages is empty"),
    ({"messages": [USER, "x"]}, "messages[1]: no object"),
    ({"messages": [{"content": "x"}]}, "messages[0]: role"),
    ({"messages": [{**USER, "content": 5}]}, "messages[0]: content"),
    ({"messages": [{**USER, "name": {}}]}, "messages[0]: name"),
    ({"messages": [{**USER, "tool_calls": "x"}]}, "messages[0]: tool_calls"),
    ({"messages": [{**USER, "tool_calls": ["x"]}]}, "messages[0]: a tool call without"),
    ({"messages": [{**USER, "tool_calls": [{"function": "x"}]}]}, "messages[0]: a tool call without"),
    ({"messages": [{**USER, "tool_calls": [{"function": {"name": "a", "arguments": 1}}]}]}, "whose arguments"),
    ({"messages": [USER], "tools": {}}, "tools is no list"),
    ({"messages": [USER], "tools": [1]}, "tools[0]: no function"),
    ({"messages": [USER], "tools": [{"function": {"name": ""}}]}, "tools[0]: a function without a name"),
    ({"messages": [USER], "tools": [{"function": {"name": "a", "description": 1}}]}, "description"),
    ({"messages": [USER], "tools": [{"function": {"name": "a", "parameters": []}}]}, "parameters"),
    ({"messages": [USER], "tools": [{"function": {"name": "a", "parameters": {"properties": 1}}}]}, "properties"),
    (
        {"messages": [USER], "tools": [{"function": {"name": "a", "parameters": {"properties": {"b": 1}}}}]},
        "a prop",
    ),
]


@pytest.mark.parametrize(("body", "wrong"), WRONG)
async def test_what_is_wrong_is_said(body: dict[str, Any], wrong: str) -> None:
    app = create_app(Bridge(Backend()), api_key="k")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://b") as client:
        response = await client.post("/v1/chat/completions", json=body, headers={"Authorization": "Bearer k"})
    assert response.status_code == 400
    assert wrong in response.json()["error"]["message"]


def test_an_ordinary_conversation_is_taken_as_it_is() -> None:
    messages: list[dict[str, Any]] = [
        USER,
        {"role": "assistant", "content": None, "tool_calls": [CALL]},
        {"role": "tool", "content": []},
    ]
    tools: list[dict[str, Any]] = [
        {"type": "function", "function": {"name": "run", "description": None, "parameters": None}}
    ]
    assert request_parts({"messages": messages, "tools": tools}) == (messages, tools)
    assert request_parts({"messages": messages, "tools": None}) == (messages, [])


async def test_half_an_emoji_is_read_as_a_missing_character() -> None:
    backend = Backend()
    app = create_app(Bridge(backend), api_key="k")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://b") as client:
        response = await client.post(
            "/v1/chat/completions",
            content=b'{"messages": [{"role": "user", "content": "cut \\uD83D here"}]}',
            headers={"Authorization": "Bearer k"},
        )
    assert response.status_code == 200
    assert "cut \ufffd here" in backend.asked


async def test_a_body_without_end_is_not_read_to_its_end() -> None:
    sent = 0

    async def endless() -> AsyncGenerator[bytes]:
        nonlocal sent
        while sent < 4 * MAX_REQUEST_BYTES:
            sent += 1 << 20
            yield b" " * (1 << 20)

    async def receive_all() -> int:
        app = create_app(Bridge(Backend()), api_key="k")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://b") as client:
            headers = {"Authorization": "Bearer k"}
            return (await client.post("/v1/chat/completions", content=endless(), headers=headers)).status_code

    assert await receive_all() == 413
    assert sent <= MAX_REQUEST_BYTES + (2 << 20)
