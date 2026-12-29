"""``--pass-env NAME``: variables of the user's own shell that this computer's tasks get, for example the token of a
private package registry. Nothing is passed on that is not named: the agent can read these values, and so can the code
it runs. They go from this computer into the task only, and they are masked in what a task reports and saves. What the
agent itself reads or prints of them is part of its conversation with the model, which goes through Code Factory."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from urllib.parse import parse_qsl, unquote, urlsplit

from codefactory.core import ConfigError, hide_values, keys_said, looks_like_key, looks_random, strong

_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
# What a task's sandbox sets itself, or what changes which code its own programs load.
_KEPT_BACK = re.compile(
    r"(?:CF_|CODEFACTORY_|OH_|OPENHANDS_|SESSION_API_KEY|LD_|DYLD_|GIT_CONFIG|PYTHON(?:PATH|HOME|STARTUP)$|"
    r"(?:PATH|HOME|USER|LOGNAME|SHELL|PWD|TMPDIR|BASH_ENV|ENV|NODE_OPTIONS)$)"
)
_SAYS_SECRET = re.compile(r"(?i)key|token|secret|pass|pwd|auth|cred|dsn|cookie|session")
_THIS_COMPUTER = ("localhost", "127.0.0.1", "::1", "0.0.0.0", "host.docker.internal")  # noqa: S104
MIN_HIDDEN_CHARS = 6
MIN_LETTERS = 12
"""From here on a value is hidden even if it is letters only."""
MAX_VALUE_CHARS = 32 * 1024


def passed_env(names: Sequence[str], environ: Mapping[str, str]) -> dict[str, str]:
    """The named variables with their values. What is secret among them is masked from now on in all this process
    writes down or sends."""
    passed: dict[str, str] = {}
    for name in names:
        if "=" in name:
            raise ConfigError(
                "bad_pass_env", "--pass-env takes a name only, without a value: others can read a command's arguments."
            )
        if not _NAME.fullmatch(name) or _KEPT_BACK.match(name):
            raise ConfigError("bad_pass_env", f"--pass-env {name[:80]}: tasks have a value of their own for this.")
        value = environ.get(name)
        if not value:
            raise ConfigError("bad_pass_env", f"--pass-env {name}: it is not set in this shell (export it first).")
        if len(value) > MAX_VALUE_CHARS:
            raise ConfigError("bad_pass_env", f"--pass-env {name}: its value is too long.")
        passed[name] = value
    hide_values(value for name, given in passed.items() for value in secrets_in(name, given))
    return passed


def secrets_in(name: str, value: str) -> list[str]:
    """What must not be seen of a variable: all of it when its name or its look says so, and what opens something in an
    address. Not ``AWS_REGION``, and not the password ``postgres``: masking ``eu-west-1`` or ``postgres`` wherever it
    stands would change the project's code in the saved diff."""
    value = value.strip()
    if "\n" in value:
        found = _in_lines(value, secret=_SAYS_SECRET.search(name) is not None)
    elif "://" in value:
        found = _in_address(value)
    else:
        looks = len(value) >= 20 and sum(c.isdigit() for c in value) >= 4 and not re.search(r"[\s/]", value)
        found = [value] if looks or (_SAYS_SECRET.search(name) and _not_a_word(value)) else keys_said(value)
    return [v for v in dict.fromkeys(found) if len(v) >= MIN_HIDDEN_CHARS]


def _not_a_word(value: str) -> bool:
    return strong(value) or len(value) >= MIN_LETTERS


def _in_lines(value: str, *, secret: bool) -> list[str]:
    """A whole file in a variable: AWS credentials, a private key, a service account. Each of its secrets may be shown
    without the others."""
    found = [value] if secret else []
    for line in value.splitlines():
        line = line.strip()
        found += keys_said(line)
        if secret and len(line) >= MIN_LETTERS and not re.search(r"[\s:=]", line.rstrip("=")):
            found.append(line)
    return found


def _in_address(value: str) -> list[str]:
    """``https://TOKEN@pypi.example/``, ``https://npm.example/TOKEN/``, ``postgres://app:password@db/app``."""
    try:
        parts = urlsplit(value)
        host, user, password = parts.hostname or "", parts.username or "", parts.password or ""
    except ValueError:
        return []
    found: list[str] = []
    if password and _not_a_word(unquote(password)):
        found += [password, unquote(password)]
    elif user and not password and _not_a_word(user):
        found += [user, unquote(user)]
    given = [unquote(part) for part in [*parts.path.split("/"), *(v for _, v in parse_qsl(parts.query))]]
    found += [part for part in given if _opens_something(part)]
    if found or (password and host not in _THIS_COMPUTER):
        found.append(value)
    return found


def _opens_something(part: str) -> bool:
    mixed = part.lower() != part and part.upper() != part
    return len(part) >= MIN_LETTERS and looks_like_key(part) and (mixed or looks_random(part))
