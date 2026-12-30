"""A task whose user saved a token of their own is charged to it, and to nobody else (D-101)."""

from __future__ import annotations

import httpx
import pytest
from pydantic import SecretStr
from structlog.testing import capture_logs

from codefactory.contracts import ModelRef
from codefactory.core import ConfigError
from codefactory.modelproxy import ModelProxy

SERVERS, ANNS = "vz_live_the-servers-000000000000", "vz_live_anns-own-0000000000000000"
SMART = ModelRef(model="vizhi/auto")
ASK = {"model": "vizhi/auto", "messages": [{"role": "user", "content": "hi"}]}


@pytest.fixture(autouse=True)
def _vizhi(monkeypatch: pytest.MonkeyPatch) -> None:  # pyright: ignore[reportUnusedFunction]
    monkeypatch.setenv("CF_VIZHI_BASE_URL", "https://vizhi.example")
    monkeypatch.setenv("CF_VIZHI_API_KEY", SERVERS)


async def test_each_task_calls_vizhi_with_the_key_of_its_user() -> None:
    got: list[tuple[str, str]] = []

    def vizhi(request: httpx.Request) -> httpx.Response:
        got.append((str(request.url), request.headers["authorization"]))
        said = {"role": "assistant", "content": f"you sent {request.headers['authorization']}"}
        return httpx.Response(200, json={"choices": [{"message": said}], "usage": {"cost": 0.01}})

    async def own_key(task_id: str, model: ModelRef) -> SecretStr | None:
        assert model == SMART
        return SecretStr(ANNS) if task_id == "anns" else None

    proxy = ModelProxy(public_base_url="http://proxy", port=0, transport=httpx.MockTransport(vizhi), user_key=own_key)
    with capture_logs() as logs:
        try:
            for task in ("anns", "bobs"):
                grant = await proxy.grant(task_id=task, owner="w", model=SMART, budget_usd=1.0)
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(proxy.app.asgi),
                    base_url="http://proxy",
                    headers={"Authorization": f"Bearer {grant.api_key.get_secret_value()}"},
                ) as sandbox:
                    answer = await sandbox.post("/v1/chat/completions", json=ASK)
                assert answer.status_code == 200
                assert ANNS not in answer.text and SERVERS not in answer.text  # a sandbox never sees either
        finally:
            await proxy.close()
    where = "https://vizhi.example/v1/chat/completions"
    assert got == [(where, f"Bearer {ANNS}"), (where, f"Bearer {SERVERS}")]
    assert ANNS not in str(logs)
    assert [e["charged_to"] for e in logs if e["event"] == "model_grant_created"] == ["user", "server"]


async def test_a_key_that_cannot_be_read_gives_no_access() -> None:
    async def own_key(task_id: str, model: ModelRef) -> SecretStr | None:
        raise ConfigError("vizhi_token_unreadable", "Save it again.")

    proxy = ModelProxy(public_base_url="http://proxy", port=0, user_key=own_key)
    with pytest.raises(ConfigError):
        await proxy.grant(task_id="t", owner="w", model=SMART, budget_usd=1.0)
    assert len(proxy.grants) == 0
    await proxy.close()
