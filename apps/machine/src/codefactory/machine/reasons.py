"""Network errors in words a user can act on, instead of exception names."""

from __future__ import annotations

import socket
import ssl

import httpx
import websockets


def plain_reason(error: BaseException) -> str:
    """Why a connection failed, for a person."""
    if isinstance(error, TimeoutError):
        return "no answer in time"
    if isinstance(error, ConnectionRefusedError):
        return "nothing answers there"
    if isinstance(error, socket.gaierror):
        return "the address is not known (is this computer online?)"
    if isinstance(error, ssl.SSLError):
        why = getattr(error, "verify_message", "") or getattr(error, "reason", "") or "TLS error"
        return f"the secure connection failed ({why})"
    if isinstance(error, websockets.exceptions.InvalidStatus):
        status = error.response.status_code
        return "it is too busy right now" if status in (403, 429, 503) else f"it answered HTTP {status}"
    if isinstance(error, httpx.TimeoutException):
        return "no answer in time"
    if isinstance(error, httpx.ConnectError):
        text = str(error).lower()
        if "refused" in text or "all connection attempts failed" in text:
            return "nothing answers there"
        if "name or service" in text or "nodename" in text or "resolution" in text:
            return "the address is not known (is this computer online?)"
        if "certificate" in text or "ssl" in text:
            return "the secure connection failed"
    if isinstance(error, OSError) and error.strerror:
        return error.strerror.lower()
    return type(error).__name__
