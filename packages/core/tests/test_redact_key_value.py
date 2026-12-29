"""``redact_text`` also catches secrets written as ``name=value`` or ``name: value`` (WS-2 R-6)."""

from __future__ import annotations

import time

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


@pytest.mark.parametrize("before", ["", "x-", "session-", "é", "é-x-", "日本", "a.", "id_1-"])
def test_a_token_is_found_after_any_text(before: str) -> None:
    token = ".".join(["eyJhbGciOiJIUzI1NiJ9", "eyJzdWIiOiIxMjM0In0", "SflKxwRJSMeKKF2QT4fwpM"])
    assert redact_text(f"{before}{token} end") == f"{before}[REDACTED] end"


@pytest.mark.parametrize("pump", ["key-", "a-", "token_", "-", "eyJ-", "key ", "key=", "bearer "])
def test_hostile_text_does_not_hold_the_process_up(pump: str) -> None:
    """Redaction runs on everything a sandbox or a machine reports, in the event loop all tasks share: 4,000
    characters of "key-" took 37 seconds."""
    began = time.perf_counter()
    redact_text(pump * (200_000 // len(pump)))
    assert time.perf_counter() - began < 2


@pytest.mark.parametrize(
    "token", ["ghp_" + "a" * 36, "sk-" + "b" * 24, "AKIA" + "C" * 16, "xoxb-" + "1" * 12, "github_pat_" + "d" * 30]
)
def test_a_token_is_found_inside_text_without_spaces(token: str) -> None:
    assert redact_text(f"\u4ee4\u724c{token}\u3002") == "\u4ee4\u724c[REDACTED]\u3002"
    assert redact_text(f"\u4ee4\u724c{token}\u6b62") == "\u4ee4\u724c[REDACTED]\u6b62"
