import json

import pytest
from pydantic import BaseModel, SecretStr

from codefactory.core import REDACTED, Settings, configure_logging, get_logger, log_context, redact_record, redact_value
from codefactory.core.logging import redact_text

BEARER = "Bearer abcdefghijklmnop1234567890"


@pytest.mark.parametrize("key", ["api_key", "CF_VIZHI_API_KEY", "token", "session_key", "Authorization", "password"])
def test_secret_looking_keys_are_redacted(key: str) -> None:
    assert redact_record({key: "value-1234"}) == {key: REDACTED}


def test_numbers_under_secret_looking_keys_are_kept() -> None:
    assert redact_record({"prompt_tokens": 1200, "max_output_tokens": None, "token_ok": True}) == {
        "prompt_tokens": 1200,
        "max_output_tokens": None,
        "token_ok": True,
    }


@pytest.mark.parametrize(
    "text",
    [
        f"curl -H 'Authorization: {BEARER}'",
        "key sk-abcdefghijklmnopqrstuvwx in text",
        "push with ghp_abcdefghijklmnopqrstuvwxyz0123",
        "pat github_pat_11AAAAAAA0abcdefghijklmnopqrstuv",
        "jwt eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2QT4",
    ],
)
def test_token_shaped_text_is_redacted_anywhere(text: str) -> None:
    redacted = redact_text(text)
    assert REDACTED in redacted
    for secret in ("abcdefghijklmnop1234567890", "sk-abc", "ghp_abc", "github_pat_11", "eyJhbGciOiJIUzI1"):
        assert secret not in redacted


def test_ordinary_text_is_untouched() -> None:
    text = "ran npm test: 3 passing, token budget fine"
    assert redact_text(text) == text


def test_nested_structures_and_secret_types() -> None:
    class Model(BaseModel):
        name: str
        api_key: str

    value = {
        "headers": {"Authorization": BEARER, "Accept": "json"},
        "items": [{"secret": "s3cr3t"}, f"log line {BEARER}"],
        "key": SecretStr("hidden"),
        "anywhere": SecretStr("hidden"),
        "model": Model(name="m", api_key="abc123"),
    }
    assert redact_value(value) == {
        "headers": {"Authorization": REDACTED, "Accept": "json"},
        "items": [{"secret": REDACTED}, f"log line Bearer {REDACTED}"],
        "key": REDACTED,
        "anywhere": REDACTED,
        "model": {"name": "m", "api_key": REDACTED},
    }


def test_logs_are_redacted_json_on_stderr_with_bound_context(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging(Settings(log_format="json", log_level="INFO", _env_file=None))  # type: ignore[call-arg]
    log = get_logger("test")
    with log_context(task_id="task-1", sandbox_id="sb-1"):
        log.info("calling model", api_key="cf-key-123", header=BEARER, prompt_tokens=5)
    log.debug("hidden at INFO")
    captured = capsys.readouterr()
    assert captured.out == ""
    lines = [json.loads(line) for line in captured.err.splitlines()]
    assert len(lines) == 1
    line = lines[0]
    assert line["event"] == "calling model"
    assert (line["task_id"], line["sandbox_id"], line["logger"]) == ("task-1", "sb-1", "test")
    assert line["api_key"] == REDACTED
    assert line["header"] == f"Bearer {REDACTED}"
    assert line["prompt_tokens"] == 5
    assert "cf-key-123" not in captured.err


def test_exception_text_is_redacted(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging(Settings(log_format="json", _env_file=None))  # type: ignore[call-arg]
    try:
        raise RuntimeError(f"upstream said {BEARER}")
    except RuntimeError:
        get_logger("test").exception("failed")
    err = capsys.readouterr().err
    assert "abcdefghijklmnop1234567890" not in err
    assert "upstream said" in err
