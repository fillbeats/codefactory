"""``--pass-env NAME``: variables of the user's own shell that this computer's tasks get, for example the token of a
private package registry. Nothing is passed on that is not named: the agent can read these values, and so can the code
it runs. They go from this computer into the task only: Code Factory does not get them, and they are masked in what a
task reports."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from urllib.parse import unquote, urlsplit

from codefactory.core import ConfigError, hide_values

_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
# What a task's sandbox sets itself, or what changes which code its own programs load.
_KEPT_BACK = re.compile(
    r"(?:CF_|CODEFACTORY_|OH_|OPENHANDS_|SESSION_API_KEY|LD_|DYLD_|GIT_CONFIG|PYTHON(?:PATH|HOME|STARTUP)$|"
    r"(?:PATH|HOME|USER|LOGNAME|SHELL|PWD|TMPDIR|BASH_ENV|ENV|NODE_OPTIONS)$)"
)
_SAYS_SECRET = re.compile(r"(?i)key|token|secret|pass|pwd|auth|cred|dsn|cookie|session")
MIN_HIDDEN_CHARS = 6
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
    """What must not be seen of a variable: all of it when its name or its look says so, and a password in an address.
    Not ``AWS_REGION``: masking ``eu-west-1`` wherever it stands would change the project's code in the saved diff."""
    found: list[str] = []
    try:
        password = urlsplit(value).password if "://" in value else None
    except ValueError:
        password = None
    if password is not None:
        found += [value, password, unquote(password)]
    digits = sum(c.isdigit() for c in value)
    looks = len(value) >= 20 and digits >= 4 and not re.search(r"[\s/]", value)
    if _SAYS_SECRET.search(name) or looks:
        found.append(value)
    return [v for v in found if len(v) >= MIN_HIDDEN_CHARS]
