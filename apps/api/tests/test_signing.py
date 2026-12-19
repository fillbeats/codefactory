"""HMAC signatures exactly as Superfill's ``signRemoteBody`` computes them (``remote.ts``)."""

from __future__ import annotations

import hashlib
import hmac

import pytest

from codefactory.api.signing import SignatureError, request_message, sign, verify

SECRET = "test-secret-not-real"  # noqa: S105 - an obviously fake test value
NOW = 1_800_000_000
BODY = b'{"callId":"c1","user":{"id":"u1"},"connectionId":null,"chatId":"chat","input":{}}'


def test_sign_matches_superfill_format() -> None:
    expected = hmac.new(SECRET.encode(), f"{NOW}.".encode() + BODY, hashlib.sha256).hexdigest()
    assert sign(SECRET, NOW, BODY) == f"sha256={expected}"


def test_good_signature_passes() -> None:
    assert verify(SECRET, timestamp=str(NOW), signature=sign(SECRET, NOW, BODY), message=BODY, now=NOW + 299) == NOW


@pytest.mark.parametrize(
    ("timestamp", "signature", "message", "now", "reason"),
    [
        (str(NOW - 301), sign(SECRET, NOW - 301, BODY), BODY, NOW, "stale_timestamp"),
        (str(NOW + 301), sign(SECRET, NOW + 301, BODY), BODY, NOW, "stale_timestamp"),
        (str(NOW), sign(SECRET, NOW, BODY), BODY.replace(b"u1", b"u2"), NOW, "bad_signature"),
        (str(NOW), sign("another-fake-secret", NOW, BODY), BODY, NOW, "bad_signature"),
        (str(NOW), sign(SECRET, NOW - 1, BODY), BODY, NOW, "bad_signature"),
        (str(NOW), sign(SECRET, NOW, BODY).upper(), BODY, NOW, "bad_signature"),
        (str(NOW), sign(SECRET, NOW, BODY).removeprefix("sha256="), BODY, NOW, "bad_signature"),
        (None, sign(SECRET, NOW, BODY), BODY, NOW, "missing_headers"),
        (str(NOW), None, BODY, NOW, "missing_headers"),
        ("-5", sign(SECRET, NOW, BODY), BODY, NOW, "bad_timestamp"),
        ("1.5e9", sign(SECRET, NOW, BODY), BODY, NOW, "bad_timestamp"),
        ("١٨٠٠٠٠٠٠٠٠", sign(SECRET, NOW, BODY), BODY, NOW, "bad_timestamp"),
    ],
)
def test_bad_signatures_fail(
    timestamp: str | None, signature: str | None, message: bytes, now: int, reason: str
) -> None:
    with pytest.raises(SignatureError) as caught:
        verify(SECRET, timestamp=timestamp, signature=signature, message=message, now=now)
    assert caught.value.reason == reason


def test_request_message_binds_method_target_and_user() -> None:
    assert request_message("get", "/v1/tasks/t1?after=3", "u1") == b"GET /v1/tasks/t1?after=3\nu1"
    assert request_message("GET", "/v1/tasks/t1", "u1") != request_message("GET", "/v1/tasks/t1", "u2")


async def test_a_signed_call_cannot_be_replayed_as_another_tool() -> None:
    """Review finding 3: get_task, approve_task and cancel_task take the same input; the tool name is signed."""
    from codefactory.api.signing import tool_message

    body = b'{"callId":"c","user":{"id":"u1"},"chatId":"h","input":{"task_id":"t"}}'
    signature = sign(SECRET, NOW, tool_message("get_task", body))
    assert verify(SECRET, timestamp=str(NOW), signature=signature, message=tool_message("get_task", body), now=NOW)
    with pytest.raises(SignatureError):
        verify(SECRET, timestamp=str(NOW), signature=signature, message=tool_message("approve_task", body), now=NOW)
