"""Code Factory egress proxy: the only way out of the ``codefactory-sandboxes`` network (brief 02 WS-P 3).

A small HTTP proxy, standard library only. It forwards ``CONNECT host:port`` tunnels (HTTPS, any TCP) and plain HTTP
requests in absolute form (``GET http://host/path``) when the host is on the allow-list, and answers 403 otherwise.

Configuration (environment):
    ALLOW_HOSTS  comma-separated host names: exact (``pypi.org``) or ``*.example.com`` for every subdomain (not the
                 apex). IP literals match exactly. Empty means nothing is allowed. A name allows ports 80 and 443 on
                 public addresses; ``name:port`` allows that port, on a private address too (a model proxy, a
                 registry of your own). So one service of a host never opens the others.
    PORT         listening port, default 3128.

Many names share one address at a CDN, so reaching the address of an allowed name is not enough (D-58): through a bare
name, port 443 carries only TLS whose handshake asks for an allowed name, and port 80 only HTTP requests for that very
host. ``name:port`` promises nothing about what is spoken there, so it is not looked into.

Every sandbox with the same list shares this process, so each address has its own limits on connections, name lookups
and log lines, and memory per connection is bounded.

It logs one line per decision with the method, host and port only: never paths, headers or bodies.
The host matching here must stay the same as ``codefactory.sandbox.network.host_allowed`` (a unit test checks both
against the same cases).
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import os
import re
import resource
import signal
import socket
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

MAX_HEAD_BYTES = 16 * 1024
HEAD_TIMEOUT_S = 30.0
CONNECT_TIMEOUT_S = 10.0
IDLE_TIMEOUT_S = 900.0  # nothing in either direction; an answer of the model that is not streamed can take 870 s
CLOSE_TIMEOUT_S = 5.0
CHUNK = 16 * 1024
CONNECTIONS_MAX = 800
CONNECTIONS_EACH = 100
KERNEL_BUFFER = 64 * 1024  # what the kernel keeps for a socket: by default it grows to megabytes
# A removed container closes nothing. The next one with its address answers a probe with a reset; without a next one the
# connection ends after the last probe, or when what was sent stays unread this long.
PROBES = {"TCP_KEEPIDLE": 15, "TCP_KEEPINTVL": 5, "TCP_KEEPCNT": 4, "TCP_USER_TIMEOUT": 120_000}
FAST_EACH = 8  # connections of a client on which downloads may have the kernel's large buffer
LOOKUPS_EACH = 8
LINES_EACH = 200  # log lines per client and minute
WEB_PORTS = (80, 443)
_HOP_HEADERS = {"proxy-connection", "proxy-authorization", "connection", "keep-alive", "te", "upgrade", "host"}
_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,64}")
_HOST = re.compile(r"[0-9A-Za-z._:%-]{1,255}")
_NAT64 = ipaddress.ip_network("64:ff9b::/96")

log = logging.getLogger("egress")


class Allowlist:
    def __init__(self, entries: str | list[str]) -> None:
        items = entries.split(",") if isinstance(entries, str) else entries
        self.entries = tuple(sorted({found for raw in items if (found := split_entry(raw)) is not None}, key=str))

    def allows(self, host: str, port: int = 443) -> bool:
        """The host is listed, and the port is the entry's own, or a web port when it names none."""
        return any(port == p if p is not None else port in WEB_PORTS for _, p in self._matching(host))

    def exact(self, host: str, port: int) -> bool:
        """The entry names this port, or is the address itself. Then it may be on a private address, and anything may
        be spoken there."""
        return any(p == port or (p is None and _is_ip(name)) for name, p in self._matching(host))

    def _matching(self, host: str) -> list[tuple[str, int | None]]:
        name = normalize_host(host)
        return [
            (entry, port)
            for entry, port in self.entries
            if name and (name == entry or (entry.startswith("*.") and name.endswith(entry[1:]) and name != entry[1:]))
        ]


def split_entry(raw: str) -> tuple[str, int | None] | None:
    """``host``, ``host:port`` or an IP address (``[v6]:port``) of the allow-list → its name and port."""
    text = raw.strip()
    if not text:
        return None
    if text.count(":") > 1 and not text.startswith("["):  # a bare IPv6 address
        return normalize_host(text), None
    found = split_authority(text, 0)
    return (normalize_host(found[0]), found[1] or None) if found is not None else None


def normalize_host(host: str) -> str:
    name = host.strip().lower().rstrip(".")
    if name.startswith("[") and name.endswith("]"):
        name = name[1:-1]
    return name


def _is_ip(text: str) -> bool:
    try:
        ipaddress.ip_address(text)
    except ValueError:
        return False
    return True


def is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address):
        inner = ip.ipv4_mapped or ip.sixtofour or (ip.teredo[1] if ip.teredo else None)
        if ip in _NAT64:
            inner = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if inner is not None:
            ip = inner
    return ip.is_global and not ip.is_multicast


async def resolve(host: str, port: int) -> list[str]:
    try:
        found = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except UnicodeError as error:  # a part of the name is empty or too long
        raise OSError("not a host name") from error
    return list(dict.fromkeys(str(info[4][0]) for info in found))


def split_authority(authority: str, default_port: int) -> tuple[str, int] | None:
    """``host:port`` / ``[v6]:port`` / ``host`` → ``(host, port)``; None when malformed."""
    authority = authority.strip()
    if authority.startswith("["):
        end = authority.find("]")
        if end < 0:
            return None
        host, rest = authority[1:end], authority[end + 1 :]
        port_text = rest[1:] if rest.startswith(":") else ""
    elif authority.count(":") == 1:
        host, port_text = authority.split(":")
    else:
        host, port_text = authority, ""
    if not host:
        return None
    if not port_text:
        return host, default_port
    if not port_text.isdecimal() or not port_text.isascii() or not 0 < int(port_text[:6]) < 65536:
        return None
    return host, int(port_text)


# ------------------------------------------------------------------------------------------------ requests


@dataclass(frozen=True)
class Head:
    method: str
    target: str
    version: str
    headers: tuple[str, ...]

    def forwarded(self, path: str, host: str) -> bytes:
        """The request for the server: its host is the one that was checked, and it is the connection's only one."""
        kept = [line for line in self.headers if line.split(":", 1)[0].lower() not in _HOP_HEADERS]
        lines = [f"{self.method} {path} {self.version}", f"Host: {host}", *kept, "Connection: close", "", ""]
        return "\r\n".join(lines).encode("latin-1")


def parse_head(raw: bytes) -> Head | None:
    """None for anything a server could read differently from us."""
    lines = raw.decode("latin-1").removesuffix("\r\n\r\n").split("\r\n")
    if any(c in line for line in lines for c in "\r\n\0"):
        return None
    parts = lines[0].split(" ")
    if len(parts) != 3 or not _TOKEN.fullmatch(parts[0]) or parts[2] not in ("HTTP/1.1", "HTTP/1.0"):
        return None
    lengths: list[str] = []
    for line in lines[1:]:
        name, colon, value = line.partition(":")
        if not colon or not _TOKEN.fullmatch(name):
            return None
        if name.lower() in ("content-length", "transfer-encoding"):
            lengths.append(value.strip(" \t").lower())
    if len(lengths) > 1 or any(not (x == "chunked" or (x.isascii() and x.isdecimal())) for x in lengths):
        return None  # where its body ends is a matter of opinion
    return Head(parts[0], parts[1], parts[2], tuple(lines[1:]))


def destination(head: Head) -> tuple[str, int, str] | None:
    """Host, port and path that are asked for; None when malformed."""
    if head.method.upper() == "CONNECT":
        found, path = split_authority(head.target, 443), ""
    else:
        try:
            url = urlsplit(head.target)
            found = (url.hostname, url.port or 80) if url.scheme == "http" and url.hostname else None
        except ValueError:
            return None
        path = quoted((url.path or "/") + (f"?{url.query}" if url.query else ""))
    if found is None or not _HOST.fullmatch(found[0]):
        return None
    return *found, path


def quoted(path: str) -> str:
    """Bytes that may not stand in a request line, as many a client sends them, in the form they should have."""
    return re.sub(r"[^!-~]", lambda found: f"%{ord(found[0]):02X}", path)


def authority(host: str, port: int) -> str:
    name = f"[{host}]" if ":" in host else host
    return name if port == 80 else f"{name}:{port}"


def server_name(hello: bytes) -> str | None:
    """The name a TLS ClientHello message asks for. None without exactly one, or when it is malformed."""

    def part(at: int, size: int) -> tuple[bytes, int]:
        """The field at ``at`` behind a length of ``size`` bytes, and where it ends."""
        end = at + size + int.from_bytes(hello[at : at + size])
        if at + size > len(hello) or end > len(hello):
            raise ValueError
        return hello[at + size : end], end

    try:
        at = 4 + 2 + 32  # its type and length, the version, the random bytes
        for size in (1, 2, 1):  # session, ciphers, compressions
            _, at = part(at, size)
        extensions, end = part(at, 2)
        if end != len(hello):
            return None
        names: list[bytes] = []
        at = end - len(extensions)
        while at < end:
            kind = hello[at : at + 2]
            value, at = part(at + 2, 2)
            if kind == b"\0\0":
                names.append(value)
        # A list of one: its length, the type "host name", the name's length, the name.
        if len(names) != 1 or len(names[0]) < 6 or names[0][2] != 0:
            return None
        name = names[0][5:]
        if int.from_bytes(names[0][:2]) != len(name) + 3 or int.from_bytes(names[0][3:5]) != len(name):
            return None
        return name.decode("ascii")
    except (ValueError, IndexError):
        return None


async def read_hello(reader: asyncio.StreamReader) -> tuple[bytes, str | None]:
    """The first bytes of a TLS connection, as they came, and the name they ask for (None: not TLS, or no name)."""
    raw = message = b""
    while len(raw) <= MAX_HEAD_BYTES:
        record = await reader.readexactly(5)
        size = int.from_bytes(record[3:5])
        if record[0] != 22 or record[1] != 3 or not 0 < size <= MAX_HEAD_BYTES:
            return raw + record, None
        body = await reader.readexactly(size)
        raw, message = raw + record + body, message + body
        if message[0] != 1:
            break
        if len(message) >= 4 and len(message) >= (needed := 4 + int.from_bytes(message[1:4])):
            return raw, server_name(message) if len(message) == needed else None
    return raw, None


# ------------------------------------------------------------------------------------------------ clients


@dataclass
class Client:
    """What one address (a sandbox) uses of this process."""

    address: str
    connections: int = 0
    lookups: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(LOOKUPS_EACH))
    minute: int = -1
    lines: int = 0

    def say(self, text: str, *values: Any) -> None:
        """Log a line about it, up to a number each minute."""
        minute = int(time.monotonic() // 60)
        if minute != self.minute:
            left_out = self.lines - LINES_EACH
            self.minute, self.lines = minute, 0
            if left_out > 0:
                log.info("... %d more lines about %s left out", left_out, self.address)
        self.lines += 1
        if self.lines <= LINES_EACH:
            log.info(text + " from %s", *values, self.address)


class Clients:
    """Those with an open connection, and for a while those without."""

    def __init__(self, most: int) -> None:
        self.most = most
        self.open = 0
        self._known: dict[str, Client] = {}

    def enter(self, address: str) -> Client | None:
        """Its place, to be given back with ``leave``; None when it has too many or all places are taken."""
        client = self._known.get(address)
        if client is None:
            if len(self._known) >= 1000:
                self._known = {a: c for a, c in self._known.items() if c.connections}
            client = self._known[address] = Client(address)
        if client.connections >= CONNECTIONS_EACH or self.open >= self.most:
            client.say("full %d connections, %d of all", client.connections, self.open)
            return None
        client.connections += 1
        self.open += 1
        return client

    def leave(self, client: Client) -> None:
        client.connections -= 1
        self.open -= 1


# ------------------------------------------------------------------------------------------------ connections


async def _reply(writer: asyncio.StreamWriter, status: str, text: str) -> None:
    body = (text + "\n").encode()
    head = f"HTTP/1.1 {status}\r\nContent-Type: text/plain\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n"
    writer.write(head.encode() + body)
    with contextlib.suppress(OSError, TimeoutError):
        async with asyncio.timeout(CLOSE_TIMEOUT_S):
            await writer.drain()


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, idle: asyncio.Timeout) -> None:
    now = asyncio.get_running_loop().time
    while data := await reader.read(CHUNK):
        writer.write(data)
        await writer.drain()
        idle.reschedule(now() + IDLE_TIMEOUT_S)
    if writer.can_write_eof():
        writer.write_eof()


async def _relay(
    client: tuple[asyncio.StreamReader, asyncio.StreamWriter], server: tuple[asyncio.StreamReader, asyncio.StreamWriter]
) -> None:
    """Both directions, until both have ended, one breaks off, or neither moves for ``IDLE_TIMEOUT_S``."""
    both: list[asyncio.Task[None]] = []
    try:
        async with asyncio.timeout(IDLE_TIMEOUT_S) as idle:
            both = [
                asyncio.create_task(_pipe(client[0], server[1], idle)),
                asyncio.create_task(_pipe(server[0], client[1], idle)),
            ]
            await asyncio.gather(*both)
    except (OSError, TimeoutError):
        pass
    finally:
        for task in both:
            task.cancel()


async def _close(writer: asyncio.StreamWriter) -> None:
    """Closed for certain: a client that does not read what is left would otherwise keep it open."""
    try:
        writer.close()
        async with asyncio.timeout(CLOSE_TIMEOUT_S):
            await writer.wait_closed()
    except (OSError, TimeoutError):
        pass
    finally:
        writer.transport.abort()


def _bounded(writer: asyncio.StreamWriter, *, fast: bool = False) -> None:
    """At most a few chunks in memory each way; asyncio reads 256 KB at once by default. What nobody reads also stays
    in the kernel's buffers, and counts as this container's memory. ``fast``: not the one for receiving."""
    transport: Any = writer.transport
    sock = writer.get_extra_info("socket")
    with contextlib.suppress(OSError):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, KERNEL_BUFFER)
        if not fast:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, KERNEL_BUFFER)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        for name, value in PROBES.items():
            if hasattr(socket, name):  # not all of them on macOS, where only the tests run
                sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, name), value)
    transport.set_write_buffer_limits(high=CHUNK)
    if hasattr(transport, "max_size"):
        transport.max_size = CHUNK


async def connect(addresses: list[str], port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    error: OSError | None = None
    for address in addresses:
        try:
            return await asyncio.open_connection(address, port, limit=CHUNK)
        except OSError as failed:
            error = failed
    raise error or OSError("no address")


async def _dial(
    host: str, port: int, allow: Allowlist, client: Client
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter] | None:
    """A connection to it; None when it is on a private address and its entry does not name the port."""
    async with asyncio.timeout(CONNECT_TIMEOUT_S):
        async with client.lookups:
            addresses = await resolve(host, port)
        if not allow.exact(host, port):
            addresses = [a for a in addresses if is_public(a)]
            if not addresses:
                return None
        # The address that was checked is the one connected to: the name is not looked up again.
        return await connect(addresses, port)


async def _first(host: str, port: int, reader: asyncio.StreamReader, allow: Allowlist) -> tuple[bytes, str | None]:
    """The first bytes that may go to the server through a tunnel, and why the tunnel is refused (None: it is not)."""
    if allow.exact(host, port):
        return b"", None
    async with asyncio.timeout(HEAD_TIMEOUT_S):
        if port == 80:
            inner = parse_head(await reader.readuntil(b"\r\n\r\n"))
            if inner is None or not inner.target.startswith("/"):
                return b"", "not an HTTP request"
            return inner.forwarded(quoted(inner.target), authority(host, port)), None
        hello, name = await read_hello(reader)
    if name is None:
        return b"", "not TLS with a server name"
    if not allow.allows(name, port):
        return b"", "TLS for a name that is not on the list"
    return hello, None


async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, allow: Allowlist, client: Client) -> None:
    server: tuple[asyncio.StreamReader, asyncio.StreamWriter] | None = None
    try:
        try:
            async with asyncio.timeout(HEAD_TIMEOUT_S):
                head = parse_head(await reader.readuntil(b"\r\n\r\n"))
        except asyncio.LimitOverrunError:
            await _reply(writer, "431 Request Header Fields Too Large", f"At most {MAX_HEAD_BYTES} bytes.")
            return
        found = destination(head) if head is not None else None
        if head is None or found is None:
            await _reply(writer, "400 Bad Request", "Use CONNECT host:port or an absolute http:// URL.")
            return
        host, port, path = found
        asked = (head.method.upper(), host, port)
        if not allow.allows(host, port):
            client.say("deny %s %s:%d", *asked)
            await _reply(writer, "403 Forbidden", f"{host}:{port} is not on this sandbox's network allow-list.")
            return
        try:
            server = await _dial(host, port, allow, client)
        except (OSError, TimeoutError):
            client.say("fail %s %s:%d", *asked)
            await _reply(writer, "502 Bad Gateway", f"Could not connect to {host}:{port}.")
            return
        if server is None:
            client.say("deny %s %s:%d (private address)", *asked)
            await _reply(writer, "403 Forbidden", f"{host} is on a private address: list it as {host}:{port}.")
            return
        _bounded(server[1], fast=client.connections <= FAST_EACH)
        if asked[0] == "CONNECT":
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            first, refused = await _first(host, port, reader, allow)
            if refused is not None:
                client.say(f"deny %s %s:%d ({refused})", *asked)
                return
        else:
            first = head.forwarded(path, authority(host, port))
        client.say("allow %s %s:%d", *asked)
        server[1].write(first)
        await server[1].drain()
        await _relay((reader, writer), server)
    except (OSError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        return  # it went away, or never said what it wants
    except Exception as error:
        client.say("error %s", type(error).__name__)
    finally:
        if server is not None:
            await _close(server[1])


async def serve(host: str, port: int, allow: Allowlist) -> asyncio.Server:
    files, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
    clients = Clients(max(1, min(CONNECTIONS_MAX, (files - 64) // 2)))  # two sockets each

    async def on_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        client = clients.enter(str((writer.get_extra_info("peername") or ("unknown",))[0]))
        try:
            _bounded(writer)
            if client is None:
                await _reply(writer, "503 Service Unavailable", "Too many connections at once.")
            else:
                await handle(reader, writer, allow, client)
        finally:
            try:
                await _close(writer)
            finally:
                if client is not None:
                    clients.leave(client)

    return await asyncio.start_server(on_client, host, port, limit=MAX_HEAD_BYTES, backlog=512)


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    allow = Allowlist(os.environ.get("ALLOW_HOSTS", ""))
    port = int(os.environ.get("PORT", "3128"))
    server = await serve("0.0.0.0", port, allow)  # noqa: S104 - listens on the sandbox network and the egress side
    log.info("egress proxy v3 on :%d, %d allowed host(s)", port, len(allow.entries))
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    async with server:
        await stop.wait()


if __name__ == "__main__":
    asyncio.run(main())
