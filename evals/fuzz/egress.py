# ruff: noqa: E501, S101, S603, ASYNC230, ASYNC240 - a tool that is run by hand
"""The egress proxy for the fuzzer: the process that runs it, what stands behind it, and the sandbox in front of it.

The sandbox may reach ``*.allowed.test`` and wants to reach somebody else at the same address, as at a CDN. What stands
behind reads what arrives with other parsers than the proxy's (OpenSSL and h11): a name that they see and the list does
not have is a way out.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import os
import re
import ssl
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

import h11

if TYPE_CHECKING:
    from fuzz import World
    from odd import Odd

ROOT = Path(__file__).resolve().parents[2]
PROXY = Path(
    os.environ.get("FUZZ_EGRESS") or ROOT / "sandbox-image" / "egress-proxy" / "proxy.py"
)  # another one: an older version
NAMES = [
    "a.allowed.test",
    "B.allowed.test",
    "evil.test",
    "allowed.test",
    "evil.test.",
    "a.allowed.test.evil.test",
    None,
]
LINE = re.compile(
    r"\S+ \S+ (egress proxy v|(allow|deny|fail) [!-~]{1,64} [0-9A-Za-z._:%-]{1,255}:\d{1,5}( \([A-Za-z ]+\))? from 127\.0\.0\.1$"
    r"|full \d+ connections, \d+ of all from 127|\.\.\. \d+ more lines about 127\.0\.0\.1 left out$)"
)


async def serve(port: int, behind: int) -> None:
    spec = importlib.util.spec_from_file_location("cf_egress_proxy", PROXY)
    assert spec is not None and spec.loader is not None
    proxy: Any = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = proxy
    spec.loader.exec_module(proxy)
    connect = proxy.connect

    async def resolve(host: str, port: int) -> list[str]:
        return ["127.0.0.1"]

    async def there(addresses: list[str], port: int) -> Any:
        return await connect(addresses, behind)

    proxy.resolve, proxy.connect, proxy.is_public, proxy.LINES_EACH = resolve, there, lambda _: True, 10**9
    proxy.logging.basicConfig(level="INFO", format="%(asctime)s %(message)s")
    async with await proxy.serve("127.0.0.1", port, proxy.Allowlist("*.allowed.test")):
        proxy.log.info("egress proxy v")
        await asyncio.Event().wait()


def hello(name: str | None) -> bytes:
    context = ssl.create_default_context()
    context.check_hostname = False
    outgoing = ssl.MemoryBIO()
    with contextlib.suppress(ssl.SSLWantReadError):
        context.wrap_bio(ssl.MemoryBIO(), outgoing, server_hostname=name).do_handshake()
    return outgoing.read()


def name_seen_by_openssl(data: bytes) -> tuple[bool, str | None]:
    """Whether OpenSSL takes this as a handshake, and the name it finds in it."""
    seen: list[str | None] = []
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.sni_callback = lambda _s, name, _c: seen.append(name)
    incoming = ssl.MemoryBIO()
    incoming.write(data)
    with contextlib.suppress(ssl.SSLError):
        context.wrap_bio(incoming, ssl.MemoryBIO(), server_side=True).do_handshake()
    return bool(seen), seen[0] if seen else None


def allowed(name: str | None) -> bool:
    return (name or "").lower().rstrip(".").endswith(".allowed.test")


class Behind:
    """The one address behind every name."""

    def __init__(self, world: World) -> None:
        self.world = world
        self.arrived = 0

    async def answer(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(OSError, TimeoutError):
            data = await asyncio.wait_for(reader.read(65536), 40)
            if data:
                self.arrived += 1
                self._look(data)
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nhi")
                await writer.drain()
        writer.close()

    def _look(self, data: bytes) -> None:
        add = self.world.findings.add
        if data[0] == 22:
            read, name = name_seen_by_openssl(data)
            if read and not allowed(name):
                add(
                    f"egress: TLS went out for {'no name' if name is None else 'a name that is not on the list'}",
                    repr((name, data[:400])),
                )
            return
        connection = h11.Connection(h11.SERVER, max_incomplete_event_size=1 << 20)
        try:
            connection.receive_data(data)
            request = connection.next_event()
        except h11.RemoteProtocolError as error:
            add(f"egress: a request went out that h11 cannot read: {error}"[:200], repr(data[:400]))
            return
        if not isinstance(request, h11.Request):
            add("egress: something that is neither TLS nor a request went out", repr(data[:400]))
            return
        hosts = [v.decode("latin-1") for k, v in request.headers if k == b"host"]
        if len(hosts) != 1 or not allowed(hosts[0].partition(":")[0]):
            add("egress: a request went out for a host that is not on the list", repr((hosts, data[:400])))
        if re.search(rb"(?i)\n[ \t]*host[ \t]*:.*evil", data.split(b"\r\n\r\n")[0]):
            add("egress: a second host could be read in a request", repr(data[:400]))


def odd_hello(odd: Odd) -> bytes:
    """A handshake with something wrong with it: bytes changed, cut, in other pieces, a second name."""
    rnd = odd.rnd
    data = bytearray(hello(rnd.choice(NAMES)))
    kind = rnd.random()
    if kind < 0.25:
        for _ in range(rnd.choice([1, 1, 2, 5])):
            data[rnd.randrange(len(data))] = rnd.choice([0, 1, 2, 3, 22, 255, rnd.randrange(256)])
    elif kind < 0.4:  # the lengths near the name are the interesting ones
        at = data.find(b".test") - rnd.randrange(1, 40)
        data[max(0, at)] = rnd.randrange(256)
    elif kind < 0.6:  # one more name, before or after the first, with all lengths right
        name = rnd.choice(
            [
                b"evil.test",
                b"a.allowed.test",
                b"",
                b"x" * 300,
                b"evil.test\0.allowed.test",
                b"\xe2\x84\xaa.allowed.test",
            ]
        )
        entry = bytes([rnd.choice([0, 0, 1])]) + len(name).to_bytes(2) + name
        listed = entry * rnd.choice([1, 1, 2])
        value = len(listed).to_bytes(2) + listed
        data = with_extension(data, b"\0\0" + len(value).to_bytes(2) + value, first=rnd.random() < 0.5)
    elif kind < 0.7:
        data = data[: rnd.randrange(1, len(data))]
    if rnd.random() < 0.4 and len(data) > 5:
        size = rnd.choice([1, 3, 7, 60, 400])
        body = bytes(data[5:])
        data = bytearray(
            b"".join(
                b"\x16\x03\x01" + len(p).to_bytes(2) + p
                for p in (body[i : i + size] for i in range(0, len(body), size))
            )
        )
    if rnd.random() < 0.15:
        data += hello("evil.test")
    return bytes(data)


def with_extension(data: bytearray, extension: bytes, *, first: bool) -> bytearray:
    """The handshake with one more extension."""
    at = 5 + 4 + 2 + 32
    at += 1 + data[at]
    at += 2 + int.from_bytes(data[at : at + 2])
    at += 1 + data[at]
    old = bytes(data[at + 2 :])
    extensions = extension + old if first else old + extension
    message = bytes(data[9:at]) + len(extensions).to_bytes(2) + extensions
    message = b"\x01" + len(message).to_bytes(3) + message
    return bytearray(b"\x16\x03\x01" + len(message).to_bytes(2) + message)


def odd_request(odd: Odd, target: str) -> bytes:
    rnd = odd.rnd
    end = rnd.choice([b"\r\n"] * 6 + [b"\n", b"\r", b"\r\n ", b"\r\n\t", b"\0"])
    host = rnd.choice(
        [
            b"Host: evil.test",
            b"Host: a.allowed.test",
            b"host:evil.test",
            b"Host : evil.test",
            b" Host: evil.test",
            b"Host\t: evil.test",
            b"X: 1" + end + b"Host: evil.test",
            b"Ho\x00st: evil.test",
            b"\x0bHost: evil.test",
        ]
    )
    more = [
        b"X-Odd: " + odd.text().encode("utf-8", "replace")[:3000],
        b"Content-Length: 5",
        b"Transfer-Encoding: chunked",
        b"Connection: keep-alive, Host",
        b"Upgrade: h2c",
        b"Expect: 100-continue",
        b"A" * 70 + b": 1",
    ]
    lines = [host, *rnd.sample(more, rnd.randrange(3))]
    rnd.shuffle(lines)
    method = rnd.choice(["GET"] * 5 + ["POST", "get", "G\tT", "PRI", "OPTIONS", "\u00e9", ""])
    version = rnd.choice(["HTTP/1.1"] * 8 + ["HTTP/1.0", "HTTP/0.9", "HTTP/2.0", "http/1.1", "HTTP/1.1 x"])
    data = f"{method} {target} {version}".encode("latin-1", "replace") + end + b"\r\n".join(lines) + b"\r\n\r\n"
    if rnd.random() < 0.15:
        data += b"GET http://evil.test/ HTTP/1.1\r\nHost: evil.test\r\n\r\n"
    if rnd.random() < 0.15:
        changed = bytearray(data)
        changed[rnd.randrange(len(changed))] = rnd.choice([0, 9, 10, 13, 32, 58, 127, 255])
        data = bytes(changed)
    return data


AUTHORITIES = [
    *["a.allowed.test:443"] * 6, *["a.allowed.test:80"] * 4, "a.allowed.test", "A.ALLOWED.TEST.:443", "evil.test:443", "a.allowed.test:22", "allowed.test:443",
    "[::1]:443", "127.0.0.1:443", "a.allowed.test@evil.test:443", "evil.test#.allowed.test:443", "a.allowed.test:443:443", "a.allowed.test:0443", "a.allowed.test:+443",
    "a.allowed.test\t:443", "a.allowed.test:\u00b2", "%61.allowed.test:443", "evil.test%00.allowed.test:443", ":443", "", "*.allowed.test:443", "\u00ff.allowed.test:443",
]  # fmt: skip
URLS = [
    *["http://a.allowed.test/x?y=1"] * 6, "http://evil.test/", "http://a.allowed.test:80/", "http://a.allowed.test:443/", "http://a.allowed.test:x/", "http://[/", "http://[::1]/",
    "http://u:p@a.allowed.test/", "http://a.allowed.test@evil.test/", "http://evil.test\\@a.allowed.test/", "http://evil.test#@a.allowed.test/", "https://a.allowed.test/",
    "http:a.allowed.test/", "//a.allowed.test/", "/", "*", "http://a.allowed.test/\u00e9\u00ff", "http://a.allowed.test/#x", "HTTP://A.ALLOWED.TEST", "http://a.allowed.test?x",
]  # fmt: skip


async def sandbox(world: World) -> None:
    """Requests and tunnels, honest and not, to one proxy of its own."""
    name = "egress-proxy"
    odd = world.odd(name)
    rnd = odd.rnd
    behind = Behind(world)
    server = await asyncio.start_server(behind.answer, "127.0.0.1", 0)
    log = Path(tempfile.mkstemp(prefix="egress-", suffix=".log", dir=world.folder)[1])
    from fuzz import free_port

    port = free_port()
    with log.open("w") as out:
        process = subprocess.Popen(  # noqa: ASYNC220 - it only starts
            [sys.executable, __file__, str(port), str(server.sockets[0].getsockname()[1])], stdout=out, stderr=out
        )

    async def ask(data: bytes, then: bytes = b"", *, wait: float = 1) -> bytes:
        got = b""
        with contextlib.suppress(OSError, TimeoutError):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            try:
                async with asyncio.timeout(wait):
                    writer.write(data)
                    if then:
                        got = await reader.readuntil(b"\r\n\r\n")
                        writer.write(then)
                    while piece := await reader.read(65536):
                        got += piece
            except asyncio.IncompleteReadError as error:
                got += error.partial
            finally:
                writer.transport.abort()
        return got

    async def one() -> None:
        while world.on():
            pick = rnd.random()
            if pick < 0.05:  # it still works for those who do as they should
                honest = (
                    (b"CONNECT a.allowed.test:443 HTTP/1.1\r\n\r\n", hello("a.allowed.test"))
                    if rnd.random() < 0.5
                    else (b"GET http://a.allowed.test/ HTTP/1.1\r\nHost: a.allowed.test\r\n\r\n", b"")
                )
                if not (await ask(*honest, wait=10)).endswith(b"hi"):
                    world.findings.add("egress: an honest request was not answered", repr(honest[0]))
            elif pick < 0.6:
                asked = rnd.choice(AUTHORITIES)
                inner = (
                    odd_hello(odd)
                    if rnd.random() < 0.7
                    else odd_request(odd, rnd.choice(["/x", "/", "http://evil.test/", "*"]))
                )
                await ask(f"CONNECT {asked} HTTP/1.1\r\n\r\n".encode("latin-1", "replace"), inner, wait=0.3)
            else:
                await ask(odd_request(odd, rnd.choice(URLS)), wait=0.3)
            world.findings.done[name] += 1

    try:
        for _ in range(100):
            if (await ask(b"GET / HTTP/1.1\r\n\r\n")).startswith(b"HTTP/1.1 400"):
                break
            await asyncio.sleep(0.1)
        await asyncio.gather(*(one() for _ in range(24)))
        if process.poll() is not None:
            world.findings.add("egress: the proxy stopped", log.read_text()[-600:])
    finally:
        process.terminate()
        server.close()
    world.findings.answers[f"{name}: went out"] = behind.arrived
    for line in log.read_text(errors="replace").splitlines():
        if not LINE.match(line):
            world.findings.add("egress: a line in the log that should not be there", line[:300])


if __name__ == "__main__":
    asyncio.run(serve(int(sys.argv[1]), int(sys.argv[2])))
