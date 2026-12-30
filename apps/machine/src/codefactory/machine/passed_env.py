"""``--pass-env NAME``: variables of the user's own shell that this computer's tasks get, for example the token of a
private package registry. Nothing is passed on that is not named: the agent can read these values, and so can the code
it runs. They go from this computer into the task only, and they are masked in what a task reports and saves. What the
agent itself reads or prints of them is part of its conversation with the model, which goes through Code Factory."""

from __future__ import annotations

import base64
import binascii
import json
import re
from collections.abc import Iterator, Mapping, Sequence
from typing import cast
from urllib.parse import parse_qsl, unquote, urlsplit

from codefactory.core import ConfigError, hide_values, keys_said, looks_like_key, looks_random, strong

_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
# What a task's sandbox sets itself, or what changes which code its own programs load.
_KEPT_BACK = re.compile(
    r"(?:CF_|CODEFACTORY_|OH_|OPENHANDS_|SESSION_API_KEY|LD_|DYLD_|GIT_CONFIG|PYTHON(?:PATH|HOME|STARTUP)$|"
    r"(?:PATH|HOME|USER|LOGNAME|SHELL|PWD|TMPDIR|BASH_ENV|ENV|NODE_OPTIONS)$)"
)
_SAYS_SECRET = re.compile(r"(?i)key|token|secret|pass|pwd|auth|cred|dsn|cookie|session|(?<![a-z])pat(?![a-z])")
_SAYS_WHO_OR_WHERE = re.compile(
    r"(?i)user|login|name|mail|ur[li]|host|server|machine|type|region|zone|project|registry|endpoint|scope|version|path"
    r"|port|database|account|(?<![a-z])id(?![a-z])|_id"
)
_IN_CONNECTION_STRING = re.compile(r"(?P<key>[A-Za-z][\w .\-]{0,60})=(?P<value>[^;]+)")
_SCHEME = re.compile(r"(?i)(?:basic|bearer|token|negotiate)\s+(?P<value>\S+)")
_IN_NETRC = re.compile(r"(?i)(?<![\w-])(?:password|passwd|account)\s{1,20}(?P<value>[^\s=:]\S{0,4000})")
_BASE64 = re.compile(r"[A-Za-z0-9+/_-]{8,}={0,2}")
_NO_PASSWORD = "x-oauth-basic"  # noqa: S105 - what GitHub wants there when the token is the user
_THIS_COMPUTER = ("localhost", "127.0.0.1", "::1", "0.0.0.0", "host.docker.internal")  # noqa: S104
MIN_HIDDEN_CHARS = 6
MIN_LETTERS = 12
"""From here on a value is hidden even if it is letters only."""
MAX_VALUE_CHARS = 32 * 1024
MAX_DEPTH = 4
"""JSON in JSON, a sign-in in base64 in JSON."""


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
    """What must not be seen of a variable: all of it when its name or its look says so, what opens something in an
    address, and each secret inside a value that holds more than one thing: a program says "login ci Winter2024!
    failed", not the whole ``COMPOSER_AUTH``. Not ``AWS_REGION``, and not the password ``postgres``: masking
    ``eu-west-1`` or ``postgres`` wherever it stands would change the project's code in the saved diff."""
    found = _found(name, value, secret=_SAYS_SECRET.search(name) is not None, depth=0)
    return [v for v in dict.fromkeys(found) if len(v) >= MIN_HIDDEN_CHARS]


def _found(name: str, value: str, *, secret: bool, depth: int) -> Iterator[str]:
    value = value.strip()
    yield from keys_said(value)
    if "\n" not in value and re.match(r"[A-Za-z][A-Za-z0-9+.\-]{0,30}://", value):
        yield from _in_address(value)
        return
    looks = len(value) >= 20 and sum(c.isdigit() for c in value) >= 4 and not re.search(r"[\s/]", value)
    if looks or (secret and _not_a_word(value)):
        yield value
    if depth < MAX_DEPTH:
        for key, part in _parts(name, value, secret=secret):
            says = _SAYS_SECRET.search(key) is not None
            handed_down = secret and not _SAYS_WHO_OR_WHERE.search(key) and (strong(part) or part.isalpha())
            yield from _found(key, part, secret=says or handed_down, depth=depth + 1)


def _parts(name: str, value: str, *, secret: bool) -> Iterator[tuple[str, str]]:
    """What a value consists of, each with what it is called."""
    if value[:1] in ("{", "["):
        try:
            yield from _strings(name, json.loads(value))
            return
        except (ValueError, RecursionError):
            pass
    if "\n" in value:  # AWS credentials, a private key, .npmrc, .netrc: each line may be shown without the others
        for line in value.splitlines():
            yield _pair(line) or (name, line)
    elif ";" in value and "=" in value:
        for pair in _IN_CONNECTION_STRING.finditer(value):
            yield pair["key"], _unquoted(pair["value"])
    elif scheme := _SCHEME.fullmatch(value):
        yield name, scheme["value"]
    elif pair := _pair(value):
        yield pair
    elif (secret or _SAYS_WHO_OR_WHERE.search(name)) and (sign_in := _sign_in(value)):
        user, password = sign_in
        yield "password", password
        yield "password", password.rpartition(":")[2]  # .pgpass: host:port:database:user:password
        if looks_random(user):
            yield "password", user
    elif secret and _BASE64.fullmatch(value) and (inside := _decoded(value)):
        yield name, inside
    for given in _IN_NETRC.finditer(value):
        yield "password", given["value"]


def _pair(line: str) -> tuple[str, str] | None:
    """``name=value`` and ``name: value``."""
    if between := re.search(r"=|:(?=\s)", line[:300]):
        key, value = line[: between.start()].strip().strip("\"'"), _unquoted(line[between.end() :])
        if key and value and not re.search(r"[\s;\"']", key):
            return key, value
    return None


def _sign_in(value: str) -> tuple[str, str] | None:
    user, _, password = value.partition(":")
    return (user, password) if user and password and not re.search(r"[\s/@\"']", user + password[:1]) else None


def _strings(name: str, data: object) -> Iterator[tuple[str, str]]:
    todo: list[tuple[str, object]] = [(name, data)]
    while todo:
        key, one = todo.pop()
        if isinstance(one, str):
            yield key, one
        elif isinstance(one, dict):
            # {"github.com": "..."} says where, and what it is stands above it.
            todo += [(k if re.fullmatch(r"\w[\w-]*", k) else key, v) for k, v in cast("dict[str, object]", one).items()]
        elif isinstance(one, list):
            todo += [(key, v) for v in cast("list[object]", one)]


def _decoded(value: str) -> str:
    """The ``user:password`` that npm, Docker and ``Authorization: Basic`` keep in base64."""
    try:
        text = base64.b64decode(value.replace("-", "+").replace("_", "/") + "=" * (-len(value) % 4)).decode()
    except (binascii.Error, ValueError):
        return ""
    return text if text.isprintable() and _sign_in(text) else ""


def _unquoted(value: str) -> str:
    value = value.strip().rstrip(",;")
    return value[1:-1] if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'" else value


def _not_a_word(value: str) -> bool:
    return strong(value) or len(value) >= MIN_LETTERS


def _in_address(value: str) -> list[str]:
    """``https://TOKEN@pypi.example/``, ``https://npm.example/TOKEN/``, ``postgres://app:password@db/app``."""
    try:
        parts = urlsplit(value)
        host, user, password = parts.hostname or "", parts.username or "", parts.password or ""
    except ValueError:
        return []
    found: list[str] = []
    if password == _NO_PASSWORD:
        password = ""
    if password and _not_a_word(unquote(password)):
        found += [password, unquote(password)]
    if user and (looks_random(user) if password else _not_a_word(user)):
        found += [user, unquote(user)]
    given = [unquote(part) for part in [*parts.path.split("/"), *(v for _, v in parse_qsl(parts.query))]]
    found += [part for part in given if _opens_something(part)]
    if found or (password and host not in _THIS_COMPUTER):
        found.append(value)
    return found


def _opens_something(part: str) -> bool:
    mixed = part.lower() != part and part.upper() != part
    return len(part) >= MIN_LETTERS and looks_like_key(part) and (mixed or looks_random(part))
