"""Code Factory egress proxy: the only way out of the ``codefactory-sandboxes`` network (brief 02 WS-P 3).

A small HTTP proxy, standard library only. It forwards ``CONNECT host:port`` tunnels (HTTPS, any TCP) and plain HTTP
requests in absolute form (``GET http://host/path``) when the host is on the allow-list, and answers 403 otherwise.

Configuration (environment):
    ALLOW_HOSTS  comma-separated host names: exact (``pypi.org``) or ``*.example.com`` for every subdomain (not the
                 apex). IP literals match exactly. Empty means nothing is allowed.
    PORT         listening port, default 3128.

It logs one line per decision with the method, host and port only: never paths, headers or bodies.
The host matching here must stay the same as ``codefactory.sandbox.network.host_allowed`` (a unit test checks both
against the same cases).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
from urllib.parse import urlsplit

MAX_HEAD_BYTES = 64 * 1024
HEAD_TIMEOUT_S = 30.0
CONNECT_TIMEOUT_S = 10.0
IDLE_TIMEOUT_S = 600.0
CHUNK = 64 * 1024
_HOP_HEADERS = {"proxy-connection", "proxy-authorization", "connection", "keep-alive", "te", "upgrade"}

log = logging.getLogger("egress")


class Allowlist:
    def __init__(self, entries: str | list[str]) -> None:
        items = entries.split(",") if isinstance(entries, str) else entries
        exact: set[str] = set()
        suffixes: set[str] = set()
        for raw in items:
            entry = normalize_host(raw)
            if not entry:
                continue
            if entry.startswith("*."):
                suffixes.add(entry[1:])  # ".example.com"
            else:
                exact.add(entry)
        self.exact = frozenset(exact)
        self.suffixes = tuple(sorted(suffixes))

    def allows(self, host: str) -> bool:
        name = normalize_host(host)
        if not name:
            return False
        if name in self.exact:
            return True
        return any(name.endswith(suffix) and len(name) > len(suffix) for suffix in self.suffixes)


def normalize_host(host: str) -> str:
    name = host.strip().lower().rstrip(".")
    if name.startswith("[") and name.endswith("]"):
        name = name[1:-1]
    return name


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
        if not allow.allows(host):
            log.info("deny %s %s:%d", method.upper(), host, port)
            await _reply(writer, "403 Forbidden", f"{host} is not on this sandbox's network allow-list.")
            return
        try:
            upstream_reader, upstream_writer = await asyncio.wait_for(
                asyncio.open_connection(host, port), CONNECT_TIMEOUT_S
            )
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
    log.info("egress proxy on :%d, %d exact host(s), %d wildcard(s)", port, len(allow.exact), len(allow.suffixes))
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    async with server:
        await stop.wait()


if __name__ == "__main__":
    asyncio.run(main())
