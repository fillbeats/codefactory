"""Superfill's request signatures (``codefactory.contracts.tools``; Superfill ``src/lib/tools/router/remote.ts``).

Tool calls::

    X-Superfill-Timestamp: <unix seconds>
    X-Superfill-Signature: sha256=<hex HMAC-SHA256 of "<timestamp>.<raw body>">

The ``/v1`` reads (no body) sign the request line and the user instead::

    X-Superfill-User: <user id>
    signed message: "<timestamp>.<METHOD> <path>[?<query>]\\n<user id>"

``path`` and ``query`` are exactly as sent on the wire (not decoded). The user id is part of the signed message, so a
captured signature cannot be replayed for another user within the 300-second window.
"""

from __future__ import annotations

import hashlib
import hmac

from codefactory.contracts.tools import SIGNATURE_MAX_AGE_S, USER_HEADER

__all__ = ["USER_HEADER", "SignatureError", "request_message", "tool_message", "verify"]
_PREFIX = "sha256="


class SignatureError(Exception):
    """The request is not signed correctly. ``reason`` is for logs only; clients just get 401."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def sign(secret: str, timestamp: int, message: bytes) -> str:
    """``sha256=<hex>`` over ``"<timestamp>." + message``, as Superfill computes it."""
    digest = hmac.new(secret.encode(), f"{timestamp}.".encode() + message, hashlib.sha256).hexdigest()
    return _PREFIX + digest


def tool_message(tool_name: str, body: bytes) -> bytes:
    """The signed message (after ``"<timestamp>."``) of a tool call: the tool name, a dot, then the raw body. Binding
    the name stops a captured ``get_task`` call from being replayed as ``approve_task`` (same input shape)."""
    return tool_name.encode() + b"." + body


def request_message(method: str, target: str, user_id: str) -> bytes:
    """The signed message (after ``"<timestamp>."``) of a ``/v1`` request. ``target`` is the raw path and query."""
    return f"{method.upper()} {target}\n{user_id}".encode()


def verify(secret: str, *, timestamp: str | None, signature: str | None, message: bytes, now: float) -> int:
    """Check a signature; return the timestamp. Raises ``SignatureError``.

    The timestamp must be at most ``SIGNATURE_MAX_AGE_S`` seconds from ``now`` (either way, for clock skew). The
    comparison is constant-time over the whole ``sha256=<hex>`` value (lowercase hex, as Node's
    ``digest("hex")`` writes it); nothing is normalized.
    """
    if not timestamp or not signature:
        raise SignatureError("missing_headers")
    if not timestamp.isascii() or not timestamp.isdigit() or len(timestamp) > 12:
        raise SignatureError("bad_timestamp")
    stamp = int(timestamp)
    if abs(now - stamp) > SIGNATURE_MAX_AGE_S:
        raise SignatureError("stale_timestamp")
    expected = sign(secret, stamp, message)
    if not hmac.compare_digest(expected.encode(), signature.encode()):
        raise SignatureError("bad_signature")
    return stamp
