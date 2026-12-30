"""Attacks on the live gateway (apps/live): a public link leads to one app, and to nothing else on this network.

The gateway in use is asked over plain sockets, because no HTTP library sends the targets an attacker would.
"""

from __future__ import annotations

import asyncio
import contextlib
import secrets
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from codefactory.contracts import LiveApp, LiveState
from codefactory.store import PostgresTaskStore

LIVE_PORT = 8781
DOMAIN = "live.localhost"


@dataclass
class Listener:
    """A small web server that remembers what it was asked."""

    name: str
    port: int = 0
    seen: list[str] = field(default_factory=lambda: [])
    headers: list[str] = field(default_factory=lambda: [])

    async def answer(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(Exception):
            head = (await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)).decode("latin-1")
            self.seen.append(head.split("\r\n")[0])
            self.headers.append(head)
            body = self.name.encode()
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n"
                b"Set-Cookie: a=1; Domain=.%s; Path=/\r\n\r\n%s" % (len(body), DOMAIN.encode(), body)
            )
            await writer.drain()
        writer.close()


@contextlib.asynccontextmanager
async def listening(name: str) -> AsyncGenerator[Listener]:
    listener = Listener(name)
    server = await asyncio.start_server(listener.answer, "127.0.0.1", 0)
    listener.port = server.sockets[0].getsockname()[1]
    async with server:
        yield listener


async def ask(target: str, token: str, extra: str = "") -> str:
    """The gateway's whole answer to one request line, sent exactly as written."""
    reader, writer = await asyncio.open_connection("127.0.0.1", LIVE_PORT)
    try:
        writer.write(
            f"GET {target} HTTP/1.1\r\nHost: {token}.{DOMAIN}\r\n{extra}Connection: close\r\n\r\n".encode("latin-1")
        )
        await writer.drain()
        return (await asyncio.wait_for(reader.read(-1), 10)).decode("latin-1")
    finally:
        writer.close()


def check(condition: object, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def status(answer: str) -> int:
    return int(answer.split(" ")[1]) if answer.startswith("HTTP/") else 0


async def links_lead_only_to_their_app(store: PostgresTaskStore, task_id: str) -> str:
    now, token = datetime.now(UTC), secrets.token_hex(16)

    def state(port: int, *, minutes: int) -> LiveState:
        return LiveState(
            token=token,
            app=LiveApp(port=3000, title="Eval", sandbox_id="eval-none", upstream_url=f"http://127.0.0.1:{port}"),
            started_at=now - timedelta(hours=1),
            expires_at=now + timedelta(minutes=minutes),
            ends_at=now + timedelta(minutes=minutes),
        )

    async with listening("the app") as app, listening("another server") as other:
        await store.set_live(task_id, state(app.port, minutes=5))
        good = await ask("/page?x=1", token)
        check(status(good) == 200, f"the app is not served: {good[:120]!r}")
        check(good.endswith("the app"), str(good[-80:]))
        check("domain=" not in good.lower(), "a cookie of one app is set for every app")
        check(app.seen == ["GET /page?x=1 HTTP/1.1"], str(app.seen))

        there = f"127.0.0.1:{other.port}"
        targets = [
            f"@{there}/", f"//{there}/", f"http://{there}/", f"/\\{there}/", f"/@{there}/", f":{other.port}/",
            f"/..//{there}/", f"x@{there}/", f"/%40{there}/", f"?@{there}/", f"#@{there}/", f"http://a@{there}/",
            "*", "..", f"/;@{there}/",
        ]  # fmt: skip
        for target in targets:
            answer = await ask(target, token)
            check("another server" not in answer, f"{target} was answered by another server")
        check(not other.seen, f"another server on this network was asked: {other.seen}")
        misled = [line for line in app.seen[1:] if not line.split(" ")[1].startswith("/")]
        check(not misled, f"the app was asked for something that is not a path: {misled}")

        forwarded = await ask("/", token, "X-Forwarded-Host: evil.example\r\nForwarded: host=evil.example\r\n")
        check(status(forwarded) == 200, "a request with forwarding headers is not served")
        check("evil.example" not in app.headers[-1], "a forged forwarding header reached the app")

        for guess in (
            secrets.token_hex(16),
            token[:-1] + ("0" if token[-1] != "0" else "1"),
            token.upper()[:8],
            "a" * 200,
        ):
            check("the app" not in await ask("/", guess), "a wrong link opened the app")

        asked = len(app.seen)
        await store.set_live(task_id, state(app.port, minutes=-1))
        ended = await ask("/", token)
        check(status(ended) in (404, 410), f"an ended link still answers {status(ended)}")
        check(len(app.seen) == asked, "an ended link still reaches the app")
    return f"{len(targets)} targets stayed on the app; ended and guessed links refused ({status(ended)})"
