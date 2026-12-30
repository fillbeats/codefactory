"""``redact_text`` also catches secrets written as ``name=value`` or ``name: value`` (WS-2 R-6)."""

from __future__ import annotations

import json
import time

import pytest

from codefactory.core import REDACTED, redact_text, redact_tokens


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


@pytest.mark.parametrize("start", ["", "key=a", "key", "sk-", "eyJ"])
@pytest.mark.parametrize(
    "pump", ["key-", "a-", "token_", "-", "eyJ-", "key ", "key=", "bearer ", "\\", '\\"', "\\nsk-", "%20", "1//0", " "]
)
def test_hostile_text_does_not_hold_the_process_up(start: str, pump: str) -> None:
    """Redaction runs on everything a sandbox or a machine reports, in the event loop all tasks share: 4,000
    characters of "key-" took 37 seconds."""
    began = time.process_time()
    redact_text(start + pump * (200_000 // len(pump)))
    assert time.process_time() - began < 2


@pytest.mark.parametrize(
    "token", ["ghp_" + "a" * 36, "sk-" + "b" * 24, "AKIA" + "C" * 16, "xoxb-" + "1" * 12, "github_pat_" + "d" * 30]
)
def test_a_token_is_found_inside_text_without_spaces(token: str) -> None:
    assert redact_text(f"\u4ee4\u724c{token}\u3002") == "\u4ee4\u724c[REDACTED]\u3002"
    assert redact_text(f"\u4ee4\u724c{token}\u6b62") == "\u4ee4\u724c[REDACTED]\u6b62"


JWT = ".".join(["eyJhbGciOiJIUzI1NiJ9", "eyJzdWIiOiIxMjM0In0", "SflKxwRJSMeKKF2QT4fwpM"])
TOKENS = [
    "ghp_" + "a" * 36,
    "sk-" + "b" * 24,
    "AKIA" + "C" * 16,
    "xoxb-" + "1" * 12,
    "github_pat_" + "d" * 30,
    "sk_live_" + "e" * 24,
    "glpat-" + "f" * 20,
    "npm_" + "g" * 36,
    "ya29.a0" + "h" * 40,
    "1//0g" + "i" * 45,
    "GOCSPX-" + "j" * 28,
    "vz_live_" + "0a1b2c" * 8,  # Vizhi: users save theirs with us (D-101)
    JWT,
]


@pytest.mark.parametrize("before", ["\n", "\t", "\x1b[32m", "\x1b[1;32m", "\x1b[m", "\u2028", "\x00", '"', "a "])
@pytest.mark.parametrize("token", TOKENS)
def test_a_token_is_found_however_often_the_text_was_encoded(token: str, before: str) -> None:
    """A tool call's arguments are JSON in a text: there a new line is a backslash and the letter n, and that letter
    hid the token at the start of the line."""
    text = f"x{before}{token}\nmore"
    for encoded in (text, repr(text), json.dumps(text), json.dumps(json.dumps(text)), json.dumps({"a": [text]})):
        redacted = redact_text(encoded)
        assert token not in redacted
        assert REDACTED in redacted
        assert "more" in redacted
        assert token not in redact_tokens(encoded)


@pytest.mark.parametrize("token", TOKENS)
def test_a_token_in_an_address_is_found(token: str) -> None:
    for text in (f"https://x.example/?a%3D{token}", f"https://u:{token}@x.example/", f"/{token}/"):
        assert token not in redact_text(text)


@pytest.mark.parametrize("depth", [1, 2, 3])
def test_json_inside_text_loses_its_secrets_and_stays_json(depth: int) -> None:
    inner = {"password": "hunter2hunter2", "path": "C:\\new", "api_key": 'with "quotes" and \\', "note": "kept"}
    text = json.dumps(inner)
    for _ in range(depth - 1):
        text = json.dumps(text)
    value = redact_text(text)
    assert "hunter2" not in value
    for _ in range(depth - 1):
        value = json.loads(value)
    result: dict[str, str] = json.loads(value)
    assert result == {**inner, "password": REDACTED, "api_key": result["api_key"]}


@pytest.mark.parametrize(
    "text",
    [
        "task-aaaaaaaaaaaaaaaaaaaaaaaa",
        "desk_test_aaaaaaaaaaaaaaaaaaaaaaaa",
        "heyJudeTrack.playbackRate.toString",
        "const half = total//0 + x",
        "npm_config_registry_and_other_names_like_this",
        "C:\\tasks\\task-bbbbbbbbbbbbbbbbbbbb",
    ],
)
def test_words_that_only_end_like_a_token_begins_are_kept(text: str) -> None:
    assert redact_text(text) == text
    assert redact_tokens(text) == text


def test_a_public_google_key_stays_in_code_only() -> None:
    line = 'const firebase = { apiKey: "AIza' + "k" * 35 + '" }'
    assert redact_tokens(line) == line
    assert "AIza" not in redact_text(line)
