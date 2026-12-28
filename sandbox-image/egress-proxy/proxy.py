"""Code Factory egress proxy: the only way out of the ``codefactory-sandboxes`` network (brief 02 WS-P 3).

A small HTTP proxy, standard library only. It forwards ``CONNECT host:port`` tunnels (HTTPS, any TCP) and plain HTTP
requests in absolute form (``GET http://host/path``) when the host is on the allow-list, and answers 403 otherwise.

Configuration (environment):
    ALLOW_HOSTS  comma-separated host names: exact (``pypi.org``) or ``*.example.com`` for every subdomain (not the
                 apex). IP literals match exactly. Empty means nothing is allowed. A name allows ports 80 and 443 on
                 public addresses; ``name:port`` allows that port, on a private address too (a model proxy, a
                 registry of your own). So one service of a host never opens the others.
    PORT         listening port, default 3128.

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
import signal
import socket
from urllib.parse import urlsplit

MAX_HEAD_BYTES = 64 * 1024
HEAD_TIMEOUT_S = 30.0
CONNECT_TIMEOUT_S = 10.0
IDLE_TIMEOUT_S = 600.0
CHUNK = 64 * 1024
WEB_PORTS = (80, 443)
_HOP_HEADERS = {"proxy-connection", "proxy-authorization", "connection", "keep-alive", "te", "upgrade"}

log = logging.getLogger("egress")


class Allowlist:
    def __init__(self, entries: str | list[str]) -> None:
        items = entries.split(",") if isinstance(entries, str) else entries
        self.entries = tuple(sorted({found for raw in items if (found := split_entry(raw)) is not None}, key=str))

    def allows(self, host: str, port: int = 443) -> bool:
        """The host is listed, and the port is the entry's own, or a web port when it names none."""
        return any(port == p if p is not None else port in WEB_PORTS for _, p in self._matching(host))

    def private_allowed(self, host: str, port: int) -> bool:
        """Whether it may be on a private address: only when the entry names the port, or is the address itself."""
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
        inner = ip.ipv4_mapped or ip.sixtofour
        if inner is not None:
            ip = inner
    return ip.is_global and not ip.is_multicast


async def resolve(host: str, port: int) -> list[str]:
    found = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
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
    if not port_text.isdigit() or not 0 < int(port_text) < 65536:
        return None
    return host, int(port_text)


async def _reply(writer: asyncio.StreamWriter, status: str, text: str) -> None:
    body = (text + "\n").encode()
    head = f"HTTP/1.1 {status}\r\nContent-Type: text/plain\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n"
    writer.write(head.encode() + body)
    with contextlib.suppress(ConnectionError):
        await writer.drain()


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            data = await asyncio.wait_for(reader.read(CHUNK), IDLE_TIMEOUT_S)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except (ConnectionError, TimeoutError, asyncio.IncompleteReadError):
        pass
    finally:
        with contextlib.suppress(Exception):
            if writer.can_write_eof():
                writer.write_eof()


async def _close(writer: asyncio.StreamWriter) -> None:
    writer.close()
    with contextlib.suppress(Exception):
        await writer.wait_closed()


async def connect(addresses: list[str], port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    error: OSError | None = None
    for address in addresses:
        try:
            return await asyncio.open_connection(address, port)
        except OSError as failed:
            error = failed
    raise error or OSError("no address")


async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, allow: Allowlist) -> None:
    upstream_writer: asyncio.StreamWriter | None = None
    try:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEAD_TIMEOUT_S)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError, ConnectionError):
            return
        lines = head.decode("latin-1").split("\r\n")
        parts = lines[0].split(" ")
        if len(parts) != 3:
            await _reply(writer, "400 Bad Request", "Malformed request line.")
            return
        method, target, version = parts
        if method.upper() == "CONNECT":
            found = split_authority(target, 443)
            path = ""
        else:
            url = urlsplit(target)
            found = (url.hostname, url.port or 80) if url.scheme == "http" and url.hostname else None
            path = (url.path or "/") + (f"?{url.query}" if url.query else "")
        if found is None:
            await _reply(writer, "400 Bad Request", "Use CONNECT host:port or an absolute http:// URL.")
            return
        host, port = found
        if not allow.allows(host, port):
            log.info("deny %s %s:%d", method.upper(), host, port)
            await _reply(writer, "403 Forbidden", f"{host}:{port} is not on this sandbox's network allow-list.")
            return
        try:
            async with asyncio.timeout(CONNECT_TIMEOUT_S):
                addresses = await resolve(host, port)
                if not allow.private_allowed(host, port):
                    addresses = [a for a in addresses if is_public(a)]
                    if not addresses:
                        log.info("deny %s %s:%d (private address)", method.upper(), host, port)
                        await _reply(
                            writer, "403 Forbidden", f"{host} is on a private address: list it as {host}:{port}."
                        )
                        return
                # The address that was checked is the one connected to: the name is not looked up again.
                upstream_reader, upstream_writer = await connect(addresses, port)
        except (OSError, TimeoutError):
            log.info("fail %s %s:%d", method.upper(), host, port)
            await _reply(writer, "502 Bad Gateway", f"Could not connect to {host}:{port}.")
            return
        log.info("allow %s %s:%d", method.upper(), host, port)
        if method.upper() == "CONNECT":
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
        else:
            kept = [line for line in lines[1:] if line and line.split(":", 1)[0].strip().lower() not in _HOP_HEADERS]
            request = "\r\n".join([f"{method} {path} {version}", *kept, "Connection: close", "", ""])
            upstream_writer.write(request.encode("latin-1"))
            await upstream_writer.drain()
        await asyncio.gather(_pipe(reader, upstream_writer), _pipe(upstream_reader, writer))
    except Exception:
        log.exception("proxy_error")
    finally:
        if upstream_writer is not None:
            await _close(upstream_writer)
        await _close(writer)


async def serve(host: str, port: int, allow: Allowlist) -> asyncio.Server:
    async def on_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await handle(reader, writer, allow)

    return await asyncio.start_server(on_client, host, port, limit=MAX_HEAD_BYTES)


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    allow = Allowlist(os.environ.get("ALLOW_HOSTS", ""))
    port = int(os.environ.get("PORT", "3128"))
    server = await serve("0.0.0.0", port, allow)  # noqa: S104 - listens on the sandbox network and the egress side
    log.info("egress proxy v2 on :%d, %d allowed host(s)", port, len(allow.entries))
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    async with server:
        await stop.wait()


if __name__ == "__main__":
    asyncio.run(main())
