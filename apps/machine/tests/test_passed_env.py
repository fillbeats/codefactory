"""``--pass-env``: a task gets what the user named, and nobody else sees it."""

import base64
import json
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


TOKEN = "9sKxQmTzRbWvLpHd"  # noqa: S105 - made up, all of these


@pytest.mark.parametrize(
    ("name", "value", "shown"),
    [
        ("PIP_EXTRA_INDEX_URL", f"https://{TOKEN}@pypi.fury.io/acme/", f"403 for the user {TOKEN}"),
        ("UV_INDEX_URL", f"https://{TOKEN}:@pypi.example.com/simple/", f"Looking in https://{TOKEN}:@pypi.example.com"),
        ("NPM_CONFIG_REGISTRY", f"https://npm.example.com/{TOKEN}/", f"GET https://npm.example.com/{TOKEN}/left-pad"),
        ("FEED", f"https://x.example/feed?a=1&t={TOKEN}", f"GET /feed?t={TOKEN}"),
        ("NEXUS_PASSWORD", "pa$$w0rd!kd#99", "https://ci:pa%24%24w0rd%21kd%2399@nexus.example.com/simple/x"),
        ("NPM_TOKEN", "acme-registry-token-4711-kd\n", "using acme-registry-token-4711-kd now"),
        ("NPM_TOKEN", "abcdefghijklmnopqrst", "using abcdefghijklmnopqrst now"),
        (
            "AWS_CREDENTIALS",
            "[a]\naws_secret_access_key=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY\n",
            "wJalrXUtnFEMI/K7M",
        ),
        ("DEPLOY_KEY", "-----BEGIN X-----\nMIIEpAIBAAKCAQEAxyzABC\nq83h\n", "a line: MIIEpAIBAAKCAQEAxyzABC"),
        ("PGURL", "postgres://app:s3cret-word@db/app", "psql: password s3cret-word is wrong"),
        ("PGURL", "postgres://admin:superuser@db.acme.internal/app", "postgres://admin:superuser@db.acme.internal/app"),
    ],
)
def test_the_usual_ways_a_tool_shows_a_token(name: str, value: str, shown: str) -> None:
    before = redact_text(shown)
    passed_env([name], {name: value})
    after = redact_text(shown.replace("wJalrXUtnFEMI/K7M", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"))
    assert "[REDACTED]" in after and after != before
    for secret in (TOKEN, "w0rd", "4711", "abcdefg", "K7M", "MIIE", "s3cret", "superuser"):
        assert secret not in after


PULL = "Winter2024!pull"
BASIC = base64.b64encode(f"ci:{PULL}".encode()).decode()
LETTERS = "kfjwqpzmxnvbtyrueiwo"


@pytest.mark.parametrize(
    ("name", "value", "secrets"),
    [
        ("COMPOSER_AUTH", {"http-basic": {"repo.example": {"username": "ci", "password": PULL}}}, [PULL]),
        ("COMPOSER_AUTH", {"github-oauth": {"github.com": LETTERS}}, [LETTERS]),
        ("DOCKER_AUTH_CONFIG", {"auths": {"https://r.example": {"auth": BASIC}}}, [BASIC, PULL]),
        ("GOOGLE_CREDENTIALS", {"client_id": "77.apps", "refresh_token": TOKEN}, [TOKEN]),
        ("JSON_IN_JSON", {"credentials": json.dumps({"password": PULL})}, [PULL]),
        ("NEXUS_AUTH", f"ci:{PULL}", [PULL]),
        ("REGISTRY_LOGIN", f"ci:{PULL}", [PULL]),
        ("NPM_AUTH", BASIC, [BASIC, PULL]),
        ("GEM_SOURCE", f"https://{TOKEN}:x-oauth-basic@gems.example/", [TOKEN]),
        ("NUGET_PAT", LETTERS, [LETTERS]),
        ("CONN", f"Server=db;User Id=app;Password={PULL};Encrypt=true", [PULL]),
        ("AZURE", "AccountName=acme;AccountKey=Eby8vdM02xNOcqFlqUwJPLlmEtlC==;X=y", ["Eby8vdM02xNOcqFlqUwJPLlmEtlC=="]),
        ("NPMRC", f"registry=https://npm.example\n//npm.example/:_auth={BASIC}", [BASIC, PULL]),
        ("NETRC", f"machine x.example\nlogin ci\npassword {PULL}", [PULL]),
        ("NETRC", f"machine x.example login ci password {PULL}", [PULL]),
        ("PGPASS", f"db.example:5432:app:ci:{PULL}", [PULL]),
        ("SERVICE_AUTH", f"user=x token={PULL}", [PULL]),
        ("EXTRA_HEADERS", f"Authorization: Basic {BASIC}", [BASIC, PULL]),
        ("UPSTREAM", "https://tok[en123456789@pypi.example/simple", ["tok[en123456789"]),
        ("UPSTREAM", "postgres://app:Winter]2024x@db/app", ["Winter]2024x"]),
    ],
)
def test_each_secret_inside_a_value_is_hidden(name: str, value: object, secrets: list[str]) -> None:
    """A program says "login ci Winter2024! failed", not the whole COMPOSER_AUTH, and only that was hidden."""
    passed_env([name], {name: value if isinstance(value, str) else json.dumps(value)})
    for secret in secrets:
        assert secret not in redact_text(f"the server says {secret} is wrong")
        assert secret not in redact_patch(f"--- a/x\n+++ b/x\n@@ -1 +1,2 @@\n a\n+{secret}\n")


@pytest.mark.parametrize("before", ["", "c", "ci:", "x:y", "user:"])
@pytest.mark.parametrize("after", ["", ":", "\n!"])
def test_base64_of_a_token_and_what_stands_next_to_it(before: str, after: str) -> None:
    value = "acme-registry-token-4711>?>~~kd"
    passed_env(["NPM_TOKEN"], {"NPM_TOKEN": value})
    for encode in (base64.b64encode, base64.urlsafe_b64encode):
        whole = encode(f"{before}{value}{after}".encode()).decode()
        left = redact_text(f"//registry.example.com/:_auth={whole}").replace("[REDACTED]", "")
        assert not any(whole[at : at + 6] in left for at in range(len(before) + 3, len(whole) - 12))


def test_an_ordinary_word_is_no_secret() -> None:
    """``postgres`` as the password of a development database: every "postgres" in the saved diff was replaced, and
    named as a key of the change, before any real one."""
    passed_env(["DATABASE_URL", "DB_PASSWORD"], {"DATABASE_URL": DEV, "DB_PASSWORD": "postgres"})
    diff = f"--- /dev/null\n+++ b/c.yml\n@@ -0,0 +1,2 @@\n+    image: postgres:16\n+    url: {DEV}\n"
    assert redact_patch(diff) == diff


DEV = "postgres://postgres:postgres@localhost:5432/app"


def test_what_is_no_secret_stays_readable() -> None:
    """Masked in the saved diff, "eu-west-1" in the code would be "[REDACTED]" when the task is resumed."""
    for name, value in [("AWS_REGION", "eu-west-1"), ("NPM_CONFIG_USERCONFIG", "/Users/me/.npmrc"), ("API_KEY", "abc")]:
        assert secrets_in(name, value) == []
    assert "p%40ss-word" in secrets_in("DATABASE_URL", "postgres://app:p%40ss-word@db/app")
    assert "p@ss-word" in secrets_in("DATABASE_URL", "postgres://app:p%40ss-word@db/app")
    assert secrets_in("REGISTRY", "http://[::1") == []
    assert secrets_in("IMAGE", "postgres:16.2-alpine") == []
    assert secrets_in("SETTINGS", "debug=true\nregion=eu-west-1") == []
    assert secrets_in("FEATURES", '{"title": "checkout.step2.title", "color": "#ff00aa"}') == []
    account = {"type": "service_account", "project_id": "acme-prod-7", "token_uri": "https://oauth2.example/token"}
    whole = json.dumps(account)
    assert secrets_in("GOOGLE_CREDENTIALS", whole) == [whole], "no part of it"
    assert secrets_in("DEEP_SECRET", "[" * 20_000) == ["[" * 20_000]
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
