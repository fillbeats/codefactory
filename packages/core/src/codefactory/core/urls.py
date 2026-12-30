"""URLs as this machine sees them."""

from __future__ import annotations

from urllib.parse import SplitResult, urlsplit, urlunsplit

# The name a sandbox uses for the host machine. On the host itself it may not resolve (macOS without Docker Desktop's
# hosts entry, Linux), so a process on the host reaches the same service on the loopback address.
SANDBOX_HOST_ALIAS = "host.docker.internal"


def split_url(url: str) -> SplitResult:
    """``url`` taken apart; every part is empty when it is none. ``urlsplit`` raises ``ValueError`` for half an IPv6
    address, ``.port`` for a port that is no number, and a line break in the middle is left out without a word: the
    host that was checked is then another than the one in the text."""
    nothing = SplitResult("", "", "", "", "")
    if not url.isprintable() or " " in url:
        return nothing
    try:
        parts = urlsplit(url)
        _ = parts.port
    except ValueError:
        return nothing
    return parts


def host_side_url(url: str) -> str:
    """``url`` as seen from the host: a sandbox-facing ``host.docker.internal`` becomes ``127.0.0.1``.

    Profiles name the model endpoint as sandboxes reach it; the doctor and the model proxy run on the host.
    """
    parts = split_url(url)
    if parts.hostname != SANDBOX_HOST_ALIAS:
        return url
    netloc = "127.0.0.1" + (f":{parts.port}" if parts.port else "")
    return urlunsplit(parts._replace(netloc=netloc))
