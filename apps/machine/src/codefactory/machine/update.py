"""Updating ``codefactory`` from the Code Factory this computer is logged in to (D-103). Nothing is installed unless
the user asks: a server that was taken over must not get its code onto every computer by itself."""

from __future__ import annotations

import asyncio
import subprocess
import tempfile
from pathlib import Path

import httpx

from codefactory.core import ConfigError
from codefactory.machine.build import differs, of_installed, parse

MAX_BYTES = 256 * 1024
TIMEOUT_S = 10.0


async def _get(url: str, *, transport: httpx.AsyncBaseTransport | None) -> bytes | None:
    """A small file of the server's; None when it cannot be had. No redirects: only the server that was approved."""
    try:
        async with (
            httpx.AsyncClient(transport=transport, timeout=TIMEOUT_S, follow_redirects=False) as client,
            client.stream("GET", url) as response,
        ):
            if response.status_code != 200:
                return None
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data += chunk
                if len(data) > MAX_BYTES:
                    return None
            return bytes(data)
    except (httpx.HTTPError, OSError, ValueError):
        return None


async def newer_build(gateway_url: str, *, transport: httpx.AsyncBaseTransport | None = None) -> str | None:
    """The server's build when it is another one than what runs here, else None (also when it cannot be told)."""
    installed = await asyncio.to_thread(of_installed)
    if not installed:
        return None
    body = await _get(f"{gateway_url.rstrip('/')}/dist/build.txt", transport=transport)
    if body is None:
        return None
    text = body.decode(errors="replace")
    return text if differs(installed, parse(text)) else None


async def install(gateway_url: str, *, transport: httpx.AsyncBaseTransport | None = None) -> int:
    """Run the server's install script, the same one a first install runs; its exit code."""
    script = await _get(f"{gateway_url.rstrip('/')}/install.sh", transport=transport)
    if script is None or not script.startswith(b"#!/bin/sh"):
        raise ConfigError("update_unavailable", f"Could not get the installer from {gateway_url}. Try again later.")
    with tempfile.TemporaryDirectory(prefix="cf-update-") as folder:
        path = Path(folder) / "install.sh"
        path.write_bytes(script)
        done = await asyncio.to_thread(subprocess.run, ["/bin/sh", str(path)], check=False)
    return done.returncode
