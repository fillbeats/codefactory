"""``codefactory login``'s device flow against a fake Superfill (D-44)."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from codefactory.contracts.machines import fingerprint
from codefactory.core import ConfigError
from codefactory.core.machine_keys import MachineKey
from codefactory.machine.config import MachineHome
from codefactory.machine.login import DeviceLogin, LoginError, check_server_url, config_from_approval

SERVER = "https://superfill.example"


class FakeSuperfill:
    def __init__(self, polls: list[tuple[int, dict[str, Any]]]) -> None:
        self.polls = polls
        self.device_bodies: list[dict[str, Any]] = []
        self.token_bodies: list[dict[str, Any]] = []
        self.fingerprint_override: str | None = None
        self.page = f"{SERVER}/cli/activate"

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert "cookie" not in request.headers and "origin" not in request.headers
        if request.url.path == "/api/cli/device":
            self.device_bodies.append(body)
            return httpx.Response(
                200,
                json={
                    "device_code": "dc-secret",
                    "user_code": "BCDF-GHJK",
                    "verification_uri": self.page,
                    "verification_uri_complete": f"{self.page}?code=BCDF-GHJK",
                    "expires_in": 600,
                    "interval": 5,
                    "fingerprint": self.fingerprint_override or fingerprint(body["public_key"]),
                },
            )
        self.token_bodies.append(body)
        status, data = self.polls.pop(0)
        return httpx.Response(status, json=data)


def login(fake: FakeSuperfill) -> DeviceLogin:
    return DeviceLogin(SERVER, transport=httpx.MockTransport(fake.handler))


async def no_sleep(_s: float) -> None:
    return None


def approved(key: MachineKey) -> dict[str, Any]:
    return {
        "machine_id": "m-1",
        "machine_name": "laptop",
        "gateway_url": "https://machines.example",
        "fingerprint": fingerprint(key.public_key),
    }


async def test_only_the_public_key_is_sent_and_polling_handles_pending_and_slow_down() -> None:
    key = MachineKey.generate()
    fake = FakeSuperfill([])
    device = login(fake)
    code = await device.start(key=key, name="laptop", platform_label="darwin-arm64")
    assert code.user_code == "BCDF-GHJK"
    sent = fake.device_bodies[0]
    assert sent == {
        "client_id": "codefactory-cli",
        "machine_name": "laptop",
        "platform": "darwin-arm64",
        "public_key": key.public_key,
    }
    fake.polls = [
        (400, {"error": "authorization_pending"}),
        (400, {"error": "slow_down"}),
        (200, approved(key)),
    ]
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    data = await device.wait(code, sleep=sleep, clock=lambda: 0.0)
    assert slept == [5, 5, 10]  # slow_down adds five seconds
    assert all(b["device_code"] == "dc-secret" for b in fake.token_bodies)
    config = config_from_approval(SERVER, data, key)
    assert (config.machine_id, config.gateway_url) == ("m-1", "https://machines.example")


async def test_a_restart_of_superfill_does_not_end_a_login_that_waits() -> None:
    """One 502 while the user was still typing the code ended ``codefactory login``."""
    key = MachineKey.generate()
    fake = FakeSuperfill(
        [(502, {}), (503, {"error": "starting"}), (500, {"error": "server_error"}), (200, approved(key))]
    )
    device = login(fake)
    started = await device.start(key=key, name="laptop", platform_label="linux")
    assert await device.wait(started, sleep=no_sleep, clock=lambda: 0.0) == approved(key)
    assert len(fake.token_bodies) == 4


async def test_a_superfill_that_stays_away_ends_the_login_when_the_code_does() -> None:
    fake = FakeSuperfill([(502, {})] * 1000)
    device = login(fake)
    started = await device.start(key=MachineKey.generate(), name="laptop", platform_label="linux")
    now = 0.0

    async def sleep(seconds: float) -> None:
        nonlocal now
        now += seconds

    with pytest.raises(LoginError) as raised:
        await device.wait(started, sleep=sleep, clock=lambda: now)
    assert raised.value.code == "expired" and now <= 600 + 5


@pytest.mark.parametrize("name", ["interval", "expires_in"])
@pytest.mark.parametrize("value", [10**12, -5, "5", 1e400, None, "soon", [], True])
async def test_odd_numbers_of_a_server_are_no_crash_and_no_endless_wait(name: str, value: Any) -> None:
    key = MachineKey.generate()

    def handler(request: httpx.Request) -> httpx.Response:
        answer = FakeSuperfill([]).handler(request)
        return httpx.Response(200, content=json.dumps({**json.loads(answer.content), name: value}))

    device = DeviceLogin(SERVER, transport=httpx.MockTransport(handler))
    try:
        code = await device.start(key=key, name="laptop", platform_label="linux")
    except LoginError as error:
        assert error.code == "bad_answer"
    else:
        assert 1 <= code.interval <= 60 and code.expires_in <= 3600


@pytest.mark.parametrize("body", [b"", b"<html>", b"null", b"[]", b"[" * 100_000, b'{"device_code": 5}'])
async def test_an_answer_that_is_none_is_said_in_words(body: bytes) -> None:
    device = DeviceLogin(SERVER, transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=body)))
    with pytest.raises(LoginError) as raised:
        await device.start(key=MachineKey.generate(), name="laptop", platform_label="linux")
    assert raised.value.code == "bad_answer"


@pytest.mark.parametrize("url", ["ftp://x", 5, "http://[broken", "https://[::1", "", "https://a b", "http://10.0.0.5"])
def test_an_approval_with_an_odd_gateway_is_said_in_words(url: Any) -> None:
    key = MachineKey.generate()
    with pytest.raises(ConfigError, match="gateway address must be"):
        config_from_approval(SERVER, {**approved(key), "gateway_url": url}, key)


@pytest.mark.parametrize(
    ("error", "code"), [("access_denied", "denied"), ("expired_token", "expired"), ("invalid_grant", "refused")]
)
async def test_a_refused_login_stops_with_why(error: str, code: str) -> None:
    key = MachineKey.generate()
    fake = FakeSuperfill([(400, {"error": error})])
    device = login(fake)
    started = await device.start(key=key, name="laptop", platform_label="linux")
    with pytest.raises(LoginError) as raised:
        await device.wait(started, sleep=no_sleep, clock=lambda: 0.0)
    assert raised.value.code == code


async def test_a_server_reporting_another_key_or_page_is_not_trusted() -> None:
    key = MachineKey.generate()
    fake = FakeSuperfill([])
    fake.fingerprint_override = fingerprint(MachineKey.generate().public_key)
    with pytest.raises(LoginError, match="another key"):
        await login(fake).start(key=key, name="x", platform_label="linux")
    fake = FakeSuperfill([])
    fake.page = "https://phish.example/cli/activate"
    with pytest.raises(LoginError, match="another site"):
        await login(fake).start(key=key, name="x", platform_label="linux")


def test_an_approval_for_another_key_or_an_insecure_gateway_is_not_saved() -> None:
    key = MachineKey.generate()
    with pytest.raises(LoginError, match="another key"):
        config_from_approval(SERVER, approved(MachineKey.generate()), key)
    insecure = approved(key) | {"gateway_url": "http://machines.example"}
    with pytest.raises(ConfigError, match="https"):
        config_from_approval(SERVER, insecure, key)


def test_plain_http_is_only_for_this_computer() -> None:
    assert check_server_url("http://localhost:3000/", what="x") == "http://localhost:3000"
    assert check_server_url("http://host.docker.internal:3000", what="x") == "http://host.docker.internal:3000"
    with pytest.raises(ConfigError):
        check_server_url("http://superfill.example", what="x")
    with pytest.raises(ConfigError):
        check_server_url("ftp://superfill.example", what="x")


def test_the_login_is_kept_owner_only_and_forgotten_on_logout(tmp_path: Any) -> None:
    home = MachineHome(tmp_path / "cf")
    key = MachineKey.generate()
    config = config_from_approval(SERVER, approved(key), key)
    home.save(config, key)
    assert oct(home.config_path.stat().st_mode & 0o777) == "0o600"
    loaded, loaded_key = home.load()
    assert loaded == config and loaded_key.public_key == key.public_key
    home.forget()
    assert not home.logged_in()


def test_the_approval_page_must_be_on_the_server() -> None:
    from codefactory.machine.login import same_site

    assert same_site("https://superfill.example", "https://superfill.example/cli/activate")
    assert not same_site("https://superfill.example", "https://superfill.example.evil.com/cli/activate")
    assert not same_site("https://superfill.example", "http://superfill.example/cli/activate")
    # A container reaching a development server on this computer; the browser opens it as localhost.
    assert same_site("http://host.docker.internal:3000", "http://localhost:3000/cli/activate")
    assert not same_site("http://host.docker.internal:3000", "http://localhost:4000/cli/activate")
    assert not same_site("https://superfill.example", "http://localhost:3000/cli/activate")
