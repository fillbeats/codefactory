"""``redact_text`` also catches secrets written as ``name=value`` or ``name: value`` (WS-2 R-6)."""

from __future__ import annotations

import pytest

from codefactory.core import redact_text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("SESSION_API_KEY=abcdef1234567890abcd", "SESSION_API_KEY=[REDACTED]"),
        ("api_key: zzzzzzzzzzzzzzzzzzzz", "api_key: [REDACTED]"),
        ("password=hunter2hunter2", "password=[REDACTED]"),
        ('{"token": "abc123abc123abc123"}', '{"token": "[REDACTED]"}'),
        ("export GITHUB_SECRET='s3cr3tvalue99'", "export GITHUB_SECRET='[REDACTED]'"),
    ],
)
def test_secret_assignments_are_redacted(text: str, expected: str) -> None:
    assert redact_text(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "cost=0.12 tokens=400 max_tokens=4096",
        "monkey=banana",
        "keyboard layout: dvorak-programmer",
        "input_tokens: 1234567",
    ],
)
def test_ordinary_text_is_left_alone(text: str) -> None:
    assert redact_text(text) == text
