"""``--pass-env``: a task gets what the user named, and nobody else sees it."""

from collections.abc import Generator
from pathlib import Path
from typing import Any, cast

import pytest

from codefactory.core import ConfigError, Settings, redact_patch, redact_record, redact_text
from codefactory.core import logging as core_logging
from codefactory.machine.executor import MachineExecutor
from codefactory.machine.passed_env import passed_env, secrets_in


@pytest.fixture(autouse=True)
def _nothing_hidden_after() -> Generator[None]:  # pyright: ignore[reportUnusedFunction]
    yield
    core_logging._hidden.clear()  # pyright: ignore[reportPrivateUsage]


def test_only_what_is_named_is_passed() -> None:
    environ = {"NPM_TOKEN": "abc123def", "AWS_REGION": "eu-west-1", "OTHER": "x"}
    assert passed_env(["NPM_TOKEN", "AWS_REGION"], environ) == {"NPM_TOKEN": "abc123def", "AWS_REGION": "eu-west-1"}
    assert passed_env([], environ) == {}


@pytest.mark.parametrize(
    "name",
    [
        "NPM_TOKEN=abc",
        "NOT_SET",
        "EMPTY",
        "PATH",
        "HOME",
        "LD_PRELOAD",
        "DYLD_INSERT_LIBRARIES",
        "CF_VIZHI_API_KEY",
        "OH_SESSION_API_KEY_HASHES_0",
        "SESSION_API_KEY",
        "NODE_OPTIONS",
        "BASH_ENV",
        "PYTHONPATH",
        "GIT_CONFIG_GLOBAL",
        "a b",
        "",
        "HUGE",
    ],
)
def test_what_cannot_be_passed_is_said(name: str) -> None:
    environ = {
        "EMPTY": "",
        "PATH": "/bin",
        "HOME": "/h",
        "LD_PRELOAD": "x",
        "CF_VIZHI_API_KEY": "k",
        "HUGE": "x" * 40_000,
    }
    with pytest.raises(ConfigError) as refused:
        passed_env([name], environ)
    assert "abc" not in refused.value.message, "a value given by mistake is not repeated"


def test_a_passed_token_is_masked_wherever_it_would_be_told() -> None:
    value = 'my "odd"\\token-1'
    passed_env(["NPM_TOKEN"], {"NPM_TOKEN": value})
    assert value not in redact_text(f"npm says {value} is wrong")
    assert redact_record({"text": f"a {value} b", "n": 1}) == {"text": "a [REDACTED] b", "n": 1}
    assert "odd" not in redact_text('{"env": "my \\"odd\\"\\\\token-1"}'), "as it stands in JSON"
    diff = f"--- a/x\n+++ b/x\n@@ -1 +1,2 @@\n {value}\n+{value}\n"
    assert redact_patch(diff) == f"--- a/x\n+++ b/x\n@@ -1 +1,2 @@\n {value}\n+[REDACTED]\n"


def test_what_is_no_secret_stays_readable() -> None:
    """Masked in the saved diff, "eu-west-1" in the code would be "[REDACTED]" when the task is resumed."""
    for name, value in [("AWS_REGION", "eu-west-1"), ("NPM_CONFIG_USERCONFIG", "/Users/me/.npmrc"), ("API_KEY", "abc")]:
        assert secrets_in(name, value) == []
    assert "p%40ss-word" in secrets_in("DATABASE_URL", "postgres://app:p%40ss-word@db/app")
    assert "p@ss-word" in secrets_in("DATABASE_URL", "postgres://app:p%40ss-word@db/app")
    assert secrets_in("REGISTRY", "http://[::1") == []
    assert secrets_in("MAILHOST", "8f3a9b2c4d5e6f708192a3b4") == ["8f3a9b2c4d5e6f708192a3b4"]


def test_the_executor_gives_them_to_its_tasks(tmp_path: Path) -> None:
    executor = MachineExecutor(
        settings=Settings(_env_file=None),  # pyright: ignore[reportCallIssue]
        sandboxes=cast(Any, None),
        engine=cast(Any, None),
        mode="host",
        runs_dir=tmp_path,
        machine_id="m",
        pass_env={"NPM_TOKEN": "abc"},
    )
    job = cast(Any, type("Job", (), {"task_id": "t", "run_id": "r", "profile": None, "keep_app_s": 0}))
    runner = executor._runner(cast(Any, None), job)  # pyright: ignore[reportPrivateUsage]
    assert runner._sandbox_env == {"NPM_TOKEN": "abc"}  # pyright: ignore[reportPrivateUsage]
