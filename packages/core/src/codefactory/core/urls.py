"""URLs as this machine sees them."""

from __future__ import annotations

from urllib.parse import urlsplit, urlunsplit

# The name a sandbox uses for the host machine. On the host itself it may not resolve (macOS without Docker Desktop's
# hosts entry, Linux), so a process on the host reaches the same service on the loopback address.
SANDBOX_HOST_ALIAS = "host.docker.internal"


def host_side_url(url: str) -> str:
    """``url`` as seen from the host: a sandbox-facing ``host.docker.internal`` becomes ``127.0.0.1``.

    Profiles name the model endpoint as sandboxes reach it; the doctor and the model proxy run on the host.
    """
    parts = urlsplit(url)
    if parts.hostname != SANDBOX_HOST_ALIAS:
        return url
    netloc = "127.0.0.1" + (f":{parts.port}" if parts.port else "")
    return urlunsplit(parts._replace(netloc=netloc))
