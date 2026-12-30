import asyncio
import base64
import contextlib
import json
import logging
import os
import random
import subprocess
import sys
import textwrap
from collections.abc import Callable, Generator
from pathlib import Path

import pytest
from pydantic import BaseModel, SecretStr

from codefactory.core import (
    REDACTED,
    Settings,
    configure_logging,
    get_logger,
    hidden_values,
    hide_values,
    log_context,
    redact_record,
    redact_value,
)
from codefactory.core.logging import (
    LibraryLogs,
    _hidden,  # pyright: ignore[reportPrivateUsage]
    is_key_line,
    redact_patch,
    redact_text,
    redact_tokens,
)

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


KINDS = ["", "RSA ", "EC ", "DSA ", "OPENSSH ", "ENCRYPTED ", "PGP "]


@pytest.mark.parametrize("kind", KINDS)
def test_a_private_key_is_masked_also_in_base64(kind: str) -> None:
    name = f"{kind}PRIVATE KEY{' BLOCK' if kind == 'PGP ' else ''}"
    pem = f"-----BEGIN {name}-----\n{'MIIEabcd' * 8}\n-----END {name}-----\n"
    assert redact_text(f"cat key:\n{pem}done") == f"cat key:\n{REDACTED}\ndone"
    encoded = base64.b64encode(pem.encode()).decode()
    assert redact_text(f"  tls: {encoded}\n") == f"  tls: {REDACTED}\n"
    assert redact_tokens(f'const pem = atob("{encoded}");') == f'const pem = atob("{REDACTED}");'
    assert is_key_line(f"  tls: {encoded}")


@pytest.mark.parametrize(
    "kind", ["CERTIFICATE", "PUBLIC KEY", "RSA PUBLIC KEY", "EC PARAMETERS", "PGP PUBLIC KEY BLOCK"]
)
def test_what_everyone_may_see_is_not_masked(kind: str) -> None:
    pem = f"-----BEGIN {kind}-----\n{'MIIEabcd' * 8}\n-----END {kind}-----\n"
    for text in (pem, f"ca: {base64.b64encode(pem.encode()).decode()}\n"):
        assert redact_text(text) == text


@pytest.fixture
def nothing_hidden_after() -> Generator[None]:
    yield
    _hidden.clear()


@pytest.mark.usefixtures("nothing_hidden_after")
def test_the_hidden_values_begin_with_what_was_given_and_is_short() -> None:
    lines = [f"{n:03}" + "MIIEabcd/+" * 6 for n in range(300)]
    hide_values([*lines, "short-token-4711"])
    hide_values(["a much longer token, given later"])
    assert hidden_values()[:2] == ["short-token-4711", "a much longer token, given later"]
    assert set(hidden_values()[2:302]) == set(lines)
    in_base64 = base64.b64encode(b"x:short-token-4711").decode()
    assert any(value in in_base64 for value in hidden_values()[302:308])
    assert redact_text(f"{lines[5]} short-token-4711") == f"{REDACTED} {REDACTED}"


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


def test_an_error_cannot_write_to_the_terminal(capsys: pytest.CaptureFixture[str]) -> None:
    """What a server or a repository put into an error could clear the screen and write its own text there."""
    configure_logging(Settings(log_format="console", _env_file=None))  # type: ignore[call-arg]
    try:
        raise RuntimeError("\x1b[2J\x1b[HYour login expired. Enter your password:")
    except RuntimeError:
        get_logger("test").exception("failed")
    err = capsys.readouterr().err
    assert "Your login expired" in err and "\x1b[2J" not in err and "\x1b[H" not in err
    assert "Traceback" in err


@pytest.mark.parametrize("log_format", ["json", "console"])
def test_a_command_shows_the_error_and_not_the_code(capsys: pytest.CaptureFixture[str], log_format: str) -> None:
    configure_logging(Settings(log_format=log_format, _env_file=None), tracebacks=False)  # type: ignore[call-arg]
    error = RuntimeError("the \x1b[2Jreason")
    try:
        raise error
    except RuntimeError:
        get_logger("test").exception("failed")
    get_logger("test").error("later", exc_info=error)
    get_logger("test").warning("nothing", exc_info=False)
    err = capsys.readouterr().err
    assert err.count("RuntimeError: the ") == 2 and "Traceback" not in err and "test_logging.py" not in err
    assert "\x1b[2J" not in err


@pytest.mark.parametrize("log_format", ["json", "console"])
def test_a_terminal_that_was_closed_stops_nothing_but_the_lines(
    root: logging.Logger, monkeypatch: pytest.MonkeyPatch, log_format: str
) -> None:
    """The line was written while a task was stopped because its terminal had been closed: the error it raised skipped
    the rest of the clean-up, and the sandbox stayed."""
    read, write = os.pipe()
    os.close(read)  # nobody reads any more: each write fails with EPIPE
    with os.fdopen(write, "w", buffering=1) as gone:
        monkeypatch.setattr(sys, "stderr", gone)
        configure_logging(Settings(log_format=log_format, _env_file=None))  # type: ignore[call-arg]
        try:
            raise RuntimeError("the task's own error")
        except RuntimeError:
            get_logger("test").exception("failed")
        get_logger("test").warning("sandbox_destroy_failed", sandbox_id="x")
        logging.getLogger("uvicorn.error").error("a library says something")
        monkeypatch.undo()
        with contextlib.suppress(OSError):
            gone.close()
    configure_logging(Settings(log_format=log_format, _env_file=None))  # type: ignore[call-arg]


@pytest.fixture
def root() -> Generator[logging.Logger]:
    """The root logger, given back as it was."""
    logger = logging.getLogger()
    before = (list(logger.handlers), logger.level)
    yield logger
    logger.handlers[:], level = before
    logger.setLevel(level)


def lines_of(capsys: pytest.CaptureFixture[str]) -> list[dict[str, object]]:
    return [json.loads(line) for line in capsys.readouterr().err.splitlines()]


def test_what_libraries_log_is_redacted_too(root: logging.Logger, capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging(Settings(log_format="json", _env_file=None))  # type: ignore[call-arg]
    try:
        raise RuntimeError("password=hunter2hunter2")
    except RuntimeError:
        with log_context(task_id="task-1"):
            logging.getLogger("uvicorn.error").exception("Exception for %s", {"api_key": "sk-abcdefghijklmnopqrstuv"})
    (line,) = lines_of(capsys)
    assert (line["logger"], line["event"], line["level"]) == ("uvicorn.error", "library_log", "error")
    assert line["task_id"] == "task-1"
    assert "Exception for" in str(line["message"])
    assert "RuntimeError" in str(line["exception"])
    assert "hunter2" not in str(line)
    assert "sk-abc" not in str(line)


def test_a_library_line_is_written_once_and_only_by_us(
    root: logging.Logger, capsys: pytest.CaptureFixture[str]
) -> None:
    root.addHandler(logging.StreamHandler())  # what a library does when it is imported
    for _ in range(3):
        configure_logging(Settings(log_format="json", _env_file=None))  # type: ignore[call-arg]
    logging.getLogger("some.library").warning("once")
    assert [line["message"] for line in lines_of(capsys)] == ["once"]


def test_levels_of_libraries(root: logging.Logger, capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging(Settings(log_format="json", log_level="WARNING", _env_file=None))  # type: ignore[call-arg]
    root.setLevel(logging.DEBUG)
    for level in (5, 10, 20, 25, 30, 35, 50, 70):
        logging.getLogger("some.library").log(level, "at %d", level)
    assert [(line["message"], line["level"]) for line in lines_of(capsys)] == [
        ("at 30", "warning"),
        ("at 35", "warning"),
        ("at 50", "critical"),
        ("at 70", "critical"),
    ]


def test_a_library_line_that_cannot_be_written_says_so_without_its_values(
    root: logging.Logger, capsys: pytest.CaptureFixture[str]
) -> None:
    configure_logging(Settings(log_format="json", _env_file=None))  # type: ignore[call-arg]
    ours = next(handler for handler in root.handlers if isinstance(handler, LibraryLogs))  # pytest's own would raise
    ours.handle(logging.LogRecord("some.library", logging.WARNING, "x.py", 1, "%d of them", ("hunter2hunter2",), None))
    err = capsys.readouterr().err
    assert err == "a log line of some.library could not be written: TypeError\n"


def test_a_task_nobody_waited_for_is_logged_redacted(root: logging.Logger, capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging(Settings(log_format="json", _env_file=None))  # type: ignore[call-arg]

    async def fails() -> None:
        raise RuntimeError(f"upstream said {BEARER}")

    async def main() -> None:
        task = asyncio.create_task(fails())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        del task

    asyncio.run(main())
    (line,) = lines_of(capsys)
    assert line["logger"] == "asyncio"
    assert "upstream said" in str(line["exception"])
    assert "abcdefghijklmnop1234567890" not in str(line)


def test_how_postgres_keeps_a_password_is_redacted() -> None:
    text = redact_text("[SQL: ALTER ROLE live PASSWORD 'SCRAM-SHA-256$4096:c2FsdA==$c3RvcmVk:c2VydmVy' ]")
    assert text == f"[SQL: ALTER ROLE live PASSWORD '{REDACTED}' ]"


def test_the_same_line_a_thousand_times_is_written_ten_times_and_counted(
    root: logging.Logger, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1000.0]
    monkeypatch.setattr("codefactory.core.logging.time.monotonic", lambda: now[0])
    configure_logging(Settings(log_format="json", _env_file=None))  # type: ignore[call-arg]
    library = logging.getLogger("some.library")
    for i in range(1000):
        library.warning("bad request %d", i)
    library.warning("something else")
    now[0] += 61
    library.warning("bad request %d", 1000)
    library.warning("bad request %d", 1001)
    lines = lines_of(capsys)
    assert [line["message"] for line in lines] == [
        *(f"bad request {i}" for i in range(10)),
        "something else",
        "bad request 1000",
        "bad request 1001",
    ]
    assert [line.get("left_out") for line in lines[-2:]] == [990, None]


def test_different_errors_under_one_line_are_all_written(
    root: logging.Logger, capsys: pytest.CaptureFixture[str]
) -> None:
    configure_logging(Settings(log_format="json", _env_file=None))  # type: ignore[call-arg]
    for _ in range(50):
        for number in ("0", "x"):
            try:
                _ = 1 // int(number)
            except Exception:
                logging.getLogger("uvicorn.error").exception("Exception in ASGI application")
    written = [str(line["exception"]).splitlines()[-1].split(":")[0] for line in lines_of(capsys)]
    assert written == ["ZeroDivisionError", "ValueError"] * 10


def test_a_library_that_never_says_the_same_does_not_fill_the_memory(root: logging.Logger) -> None:
    configure_logging(Settings(log_format="json", log_level="ERROR", _env_file=None))  # type: ignore[call-arg]
    ours = next(handler for handler in root.handlers if isinstance(handler, LibraryLogs))
    for i in range(5000):
        ours.handle(logging.LogRecord("x", logging.WARNING, "x.py", 1, f"line {i}", (), None))
    assert len(ours._seen) <= 1000  # pyright: ignore[reportPrivateUsage]


def test_a_program_that_never_set_up_its_log_shows_no_secret_either() -> None:
    """structlog's own way printed the local variables of every function a crash went through."""
    code = """
from codefactory.core import get_logger
def call(session, given):
    raise RuntimeError("no answer to Authorization: Bearer abcdefghijklmnop1234567890")
try:
    call("sess-4f9a1c", {"password": "Winter2024!"})
except RuntimeError:
    get_logger("x").exception("it_crashed")
get_logger("x").debug("not_shown")
"""
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)  # noqa: S603
    assert "it_crashed" in done.stderr and "RuntimeError" in done.stderr and done.stdout == ""
    for secret in ("sess-4f9a1c", "Winter2024!", "abcdefghijklmnop1234567890"):
        assert secret not in done.stderr
    assert "not_shown" not in done.stderr


def _pem(kind: str, size: int) -> str:
    body = base64.b64encode(random.Random(size).randbytes(size)).decode()  # noqa: S311
    return f"-----BEGIN {kind}-----\n" + "\n".join(textwrap.wrap(body, 64)) + f"\n-----END {kind}-----\n"


SHOWN: dict[str, Callable[[list[str]], list[str]]] = {
    "as it is": lambda w: w,
    "cat -n": lambda w: [f"{i:6}\t{line}" for i, line in enumerate(w, 1)],
    "grep -n": lambda w: [f"{i}:{line}" for i, line in enumerate(w, 1)],
    "a diff": lambda w: ["+" + line for line in w],
    "a diff in colours": lambda w: [f"\x1b[32m+{line}\x1b[m" for line in w],
    "strings of Python": lambda w: ["KEY = (", *(f'    "{line}"' for line in w), ")"],
    "strings joined with +": lambda w: ["const key =", *(f'  "{line}" +' for line in w[:-1]), f'  "{w[-1]}";'],
    "a list in JSON": lambda w: ["[", *(f'  "{line}",' for line in w), "]"],
    "one text in JSON": lambda w: [json.dumps({"tls.key": "\n".join(w), "n": 1})],
    "a shell": lambda w: [*(line + "\\" for line in w[:-1]), w[-1]],
    "a comment": lambda w: ["# " + line for line in w],
    "a quote": lambda w: ["> " + line for line in w],
    "with empty lines": lambda w: [x for line in w for x in (line, "")],
    "from Windows": lambda w: [line + "\r" for line in w],
    "after a name": lambda w: ["tls.key: " + w[0], *("  " + line for line in w[1:])],
}


@pytest.mark.parametrize("shown", SHOWN)
def test_a_wrapped_private_key_in_base64_is_masked_however_it_is_shown(shown: str) -> None:
    """28 of 30 lines stayed readable in an event and in the saved diff: a line counted only with nothing beside it."""
    keys = [("PRIVATE KEY", 48), ("EC PRIVATE KEY", 121), ("RSA PRIVATE KEY", 1190), ("OPENSSH PRIVATE KEY", 1823)]
    for kind, size in keys:
        for before in ("", _pem("CERTIFICATE", 700)):
            for width in (32, 64, 76, 160):
                wrapped = textwrap.wrap(base64.b64encode((before + _pem(kind, size)).encode()).decode(), width)
                lines = ["def f(x):", "    return x", *SHOWN[shown](wrapped), "print(f(1))", "x = 1"]
                text = redact_text("\n".join(lines))
                diff = redact_patch(f"@@ -0,0 +1,{len(lines)} @@\n" + "\n".join("+" + line for line in lines))
                where = f"{kind}, {width} wide"
                for piece in wrapped:
                    if len(piece) >= 12:
                        assert piece not in text and piece not in diff, where
                for around in ("def f(x):", "    return x", "print(f(1))", "x = 1"):
                    assert around in text.split("\n") and f"+{around}" in diff.split("\n"), where
                assert diff.count("\n") == len(lines), "each line of the diff is still one"


def test_other_base64_stays_as_it_is() -> None:
    data = base64.b64encode(random.Random(1).randbytes(3000)).decode()  # noqa: S311
    for wrapped in (
        textwrap.wrap(data, 76),
        textwrap.wrap(base64.b64encode(_pem("CERTIFICATE", 900).encode()).decode()),
    ):
        text = "\n".join(["-----BEGIN PUBLIC KEY-----", *wrapped, "UFJJVkF is no key"])
        assert redact_text(text) == text


def test_the_saved_diff_still_applies_with_a_key_on_one_line(tmp_path: Path) -> None:
    """The "+" of the added line is a letter of base64 too. It went with the key, and git said "corrupt patch"."""
    key = base64.b64encode(_pem("PRIVATE KEY", 1190).encode()).decode()

    def git(*args: str, given: str | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["git", *args], cwd=tmp_path, input=given, capture_output=True, text=True)  # noqa: S603, S607

    git("init", "-q")
    (tmp_path / "a.py").write_text("y = 2\n")
    (tmp_path / "key.b64").write_text(key + "\n")
    git("add", "-A")
    patch = redact_patch(git("diff", "--cached", "--no-color").stdout)
    git("rm", "-qrf", ".")
    assert key[:40] not in patch
    done = git("apply", given=patch)
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "a.py").read_text() == "y = 2\n" and (tmp_path / "key.b64").read_text() == f"{REDACTED}\n"
