"""``codefactory login``: the device login against Superfill (RFC 8628 style, D-44).

1. A new Ed25519 key is made here. Only its public half is sent, with the machine's name and platform.
2. Superfill answers with a short code and a page; the user opens it (signed in, with their second factor), checks
   that the code and the key's fingerprint match what this terminal shows, and approves.
3. This command polls until it is approved, denied or expired, then keeps the key (0600) and the machine's id.

Nothing secret ever comes back from the server: the private key is the machine's only credential.
"""

from __future__ import annotations

import asyncio
import platform
import socket
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx
from pydantic import ValidationError

from codefactory.contracts.machines import MACHINE_NAME_MAX, clean_label, fingerprint
from codefactory.core import ConfigError, split_url
from codefactory.core.machine_keys import MachineKey
from codefactory.core.text import parse_object
from codefactory.machine.config import LOOPBACK_HOSTS, MachineConfig
from codefactory.machine.reasons import plain_reason

CLIENT_ID = "codefactory-cli"
GRANT_TYPE = "urn:ietf:params:oauth:grant-type:device_code"
TIMEOUT_S = 20.0
LONGEST_WAIT_S = 60
LONGEST_LOGIN_S = 3600


class LoginError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True, slots=True)
class DeviceCode:
    device_code: str
    user_code: str
    verification_uri: str
    verification_uri_complete: str
    expires_in: int
    interval: int
    fingerprint: str


def check_server_url(url: str, *, what: str) -> str:
    """An https URL, or http to this computer only. Returns it without a trailing slash."""
    parts = split_url(url)
    host = (parts.hostname or "").lower()
    if parts.scheme == "https" and host:
        return url.rstrip("/")
    if parts.scheme == "http" and (host in LOOPBACK_HOSTS or host.endswith(".localhost")):
        return url.rstrip("/")
    raise ConfigError("insecure_url", f"{what} must be an https:// address (http only to this computer): {url}")


def same_site(server: str, link: str) -> bool:
    """Whether the approval page ``link`` is on ``server``. One exception, for development only: a container reaches
    a server on this computer as ``host.docker.internal`` while the server names its page ``localhost`` (the browser
    runs on the computer), over plain http and on the same port."""
    ours, page = split_url(server), split_url(link)
    if ours.netloc and (ours.scheme, ours.netloc) == (page.scheme, page.netloc):
        return True
    return (
        ours.scheme == page.scheme == "http"
        and ours.hostname == "host.docker.internal"
        and page.hostname in ("localhost", "127.0.0.1")
        and ours.port == page.port
    )


def default_machine_name() -> str:
    name = clean_label(socket.gethostname().split(".")[0]) or "my-computer"
    return name[:MACHINE_NAME_MAX]


def machine_platform(*, in_container: bool) -> str:
    system = platform.system().lower() or "unknown"
    label = f"{system}-{platform.machine().lower() or 'unknown'}"
    return f"{label} (docker)" if in_container else label


class DeviceLogin:
    """The HTTP side of the login. ``transport`` is for tests."""

    def __init__(self, server: str, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.server = check_server_url(server, what="The Superfill address")
        self._transport = transport

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.server,
            timeout=TIMEOUT_S,
            transport=self._transport,
            follow_redirects=False,
            headers={"Accept": "application/json", "User-Agent": "codefactory-cli"},
        )

    async def start(self, *, key: MachineKey, name: str, platform_label: str) -> DeviceCode:
        body = {
            "client_id": CLIENT_ID,
            "machine_name": name,
            "platform": platform_label,
            "public_key": key.public_key,
        }
        async with self._client() as client:
            try:
                response = await client.post("/api/cli/device", json=body)
            except httpx.HTTPError as error:
                why = plain_reason(error)
                raise LoginError("unreachable", f"Could not reach {self.server}: {why}.") from None
        data = _json(response)
        if response.status_code == 429:
            raise LoginError("rate_limited", "Too many login attempts from this network. Wait a few minutes.")
        if response.status_code != 200:
            said = data.get("message") or data.get("error_description") or data.get("error")
            raise LoginError(
                "refused",
                str(said)
                if said
                else f"{self.server} does not answer like Superfill (HTTP {response.status_code}). Check --server.",
            )
        try:
            code = DeviceCode(
                device_code=str(data["device_code"]),
                user_code=str(data["user_code"]),
                verification_uri=str(data["verification_uri"]),
                verification_uri_complete=str(data["verification_uri_complete"]),
                expires_in=min(int(data["expires_in"]), LONGEST_LOGIN_S),
                interval=min(max(1, int(data["interval"])), LONGEST_WAIT_S),
                fingerprint=str(data["fingerprint"]),
            )
        except (KeyError, TypeError, ValueError, OverflowError):
            raise LoginError("bad_answer", "The server sent an unexpected answer.") from None
        if code.fingerprint != fingerprint(key.public_key):
            raise LoginError("fingerprint_mismatch", "The server reported another key than this one. Not continuing.")
        for link in (code.verification_uri, code.verification_uri_complete):
            if not same_site(self.server, link):
                raise LoginError("bad_answer", "The server sent an approval page on another site. Not continuing.")
        return code

    async def wait(
        self,
        code: DeviceCode,
        *,
        sleep: Callable[[float], Any] = asyncio.sleep,
        clock: Callable[[], float] | None = None,
    ) -> dict[str, Any]:
        """Poll until approved. Returns ``{machine_id, machine_name, gateway_url, fingerprint}``."""
        loop_clock = clock or asyncio.get_running_loop().time
        deadline = loop_clock() + code.expires_in
        interval = float(code.interval)
        body = {"grant_type": GRANT_TYPE, "device_code": code.device_code, "client_id": CLIENT_ID}
        async with self._client() as client:
            while loop_clock() < deadline:
                await sleep(interval)
                try:
                    response = await client.post("/api/cli/token", json=body)
                except httpx.HTTPError:
                    continue  # a network blip: try again at the next interval
                data = _json(response)
                if response.status_code == 200:
                    return data
                error = str(data.get("error") or "")
                if error == "authorization_pending":
                    continue
                if error == "slow_down":
                    interval += 5
                    continue
                if response.status_code == 429:
                    interval += 5
                    continue
                if response.status_code >= 500:
                    continue  # it is being restarted, or what stands in front of it cannot reach it
                if error == "access_denied":
                    raise LoginError("denied", "The login was denied in the browser.")
                if error == "expired_token":
                    raise LoginError("expired", "The code expired. Run codefactory login again.")
                raise LoginError("refused", str(data.get("error_description") or error or response.status_code))
        raise LoginError("expired", "The code expired. Run codefactory login again.")


def config_from_approval(server: str, data: dict[str, Any], key: MachineKey) -> MachineConfig:
    try:
        config = MachineConfig(
            server=server,
            gateway_url=check_server_url(str(data["gateway_url"]), what="The Code Factory gateway address"),
            machine_id=str(data["machine_id"]),
            machine_name=str(data["machine_name"]),
            fingerprint=str(data["fingerprint"]),
        )
    except (KeyError, ValidationError):
        raise LoginError("bad_answer", "The server sent an unexpected answer.") from None
    if config.fingerprint != fingerprint(key.public_key):
        raise LoginError("fingerprint_mismatch", "The server approved another key than this one. Not saving it.")
    return config


def _json(response: httpx.Response) -> dict[str, Any]:
    return parse_object(response.content)
