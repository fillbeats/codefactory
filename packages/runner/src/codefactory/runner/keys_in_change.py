"""Keys and passwords in the agent's change. The user approves a change by its files and its summary, and in the saved
diff a token is masked: nobody would see that a real one is about to be pushed for everyone who can read the repository.
So the places are named. It stays the user's decision: tests are full of tokens that open nothing.

The search runs in the sandbox, over the whole change, and only what it finds comes back. The saved diff is no place to
look: it ends after 5 MB, and git leaves out of it what the repository's own ``.gitattributes`` calls binary, which is
what built files often are, and text in UTF-16."""

from __future__ import annotations

import re
import shlex
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from codefactory.agent import AgentWorkspace
from codefactory.contracts import KEYS_MAX
from codefactory.core import (
    KEY_ACROSS_LINES,
    KEY_IN_BASE64,
    KEY_WORDS,
    diff_path,
    get_logger,
    hidden_values,
    is_key_line,
    keys_said,
)
from codefactory.runner.workspace_ops import DIFF, short_path

log = get_logger(__name__)

PER_FILE = 3
SEARCH_TIMEOUT_S = 180.0
MAX_FOUND_BYTES = 4_000_000
MAX_FOUND_LINE = 40_000
"""One place can be a line of several megabytes. This is more than the longest value ``--pass-env`` takes. What is cut
here counts as not searched."""
MAX_WORDS = 200
WORDS_NAME = ".git/codefactory-search"
_END = "@@ -0,0 +0,0 @@"
"""No hunk of a real diff says this: git wrote all of the diff."""
_NUMBER = re.compile(r"([0-9]{1,12}):(?=$|\+\+\+ |@@ )")  # and not a key that begins like this (Telegram's do)
_HUNK = re.compile(r"@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_ENV_EXAMPLE = re.compile(r"example|sample|template|dist|default|test|\.ts$|\.js$|\.py$", re.IGNORECASE)
_KEY_FILES = re.compile(r"(?i)^(?:id_(?:rsa|dsa|ecdsa|ed25519)|.*\.(?:p12|pfx|jks|keystore))$")


@dataclass(frozen=True, slots=True)
class KeysFound:
    places: list[str] = field(default_factory=lambda: [])
    """``path:line``, or ``path`` for a file that is there to hold secrets."""
    complete: bool = True
    """False: the change, or the end of it, could not be searched."""


async def find_keys(ws: AgentWorkspace, baseline_sha: str, tree: str, files: list[str], *, request: str) -> KeysFound:
    """Where the change from ``baseline_sha`` to ``tree`` seems to hold a key. ``request``: a key the user gave there
    often has no shape of its own; that it stands in the code now tells."""
    if not files:
        return KeysFound()
    said = [word for word in dict.fromkeys([*keys_said(request), *hidden_values()]) if word.isprintable()][:MAX_WORDS]
    words = ""
    if said:  # in a file: everyone on the computer can read a command
        words = f" -f {shlex.quote(WORDS_NAME)}"
        literal = (re.sub(r"[\\.\[(){*+?^$|]", r"\\\g<0>", word) for word in said)
        await ws.upload("".join(f"{word}\n" for word in literal).encode(), f"{ws.workdir.rstrip('/')}/{WORDS_NAME}")
    try:
        done = await ws.execute(
            f"{{ {DIFF} --text --unified=0 {baseline_sha} {tree} && printf '\\n%s\\n' {shlex.quote(_END)}; }}"
            # UTF-16 is ASCII with zero bytes; "\\ No newline at end of file" is not a line of the file
            " | LC_ALL=C tr -d '\\000' | LC_ALL=C grep -av '^\\\\'"
            f" | LC_ALL=C grep -anE{_LINES}{words} | LC_ALL=C grep -aoE{_PLACES}{words}"
            f" | LC_ALL=C cut -b1-{MAX_FOUND_LINE} | head -c {MAX_FOUND_BYTES}",
            timeout_s=SEARCH_TIMEOUT_S,
        )
    finally:
        if said:
            await ws.execute(f"rm -f {shlex.quote(WORDS_NAME)}", timeout_s=30)
    found = places(done.stdout.split("\n"), said)
    if not found.complete:
        log.warning("change_not_searched", exit_code=done.exit_code, timed_out=done.timed_out)
        named = [short_path(path) for path in files if _holds_secrets(path.strip('"'))]
        return KeysFound(list(dict.fromkeys([*named, *found.places]))[:KEYS_MAX], complete=False)
    return found


# What grep looks for: where the diff is, and what may be a key. Loosely: what it finds is looked at again here, with
# the rules everything else is masked by. First whole lines, without what must stand before a key ("sk-", and not
# "task-list-item"): the grep of macOS needs ten times as long for that.
_HEADERS = (r"\+\+\+ .*", r"@@ -[0-9,]+ \+[0-9,]+ @@")
_PRIVATE = "-----BEGIN [A-Z ]*PRIVATE KEY( BLOCK)?-----"
# A sign-in token has a full stop in it, and the source map inside a file, which begins like one, has none.
_AFTER = {"eyJ": r"[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8}"}
_SHAPES = tuple(word.replace("(?:", "(") + _AFTER.get(word, "[A-Za-z0-9_.-]{10}") for word in KEY_WORDS)
_HEX = "[0-9A-Fa-f]"
_BEFORE = ("[^A-Za-z0-9_]", r"\\[abefnrtv]", f"%{_HEX * 2}", rf"\\x{_HEX * 2}", rf"\\u{_HEX * 4}", r"\[[0-9;]*m")
_REST = "[^][:space:]\"'`<>,;(){}]*"


def _expressions(*expressions: str) -> str:
    return "".join(f" -e {shlex.quote(expression)}" for expression in expressions)


_LINES = _expressions(*(f"^{header}" for header in _HEADERS), _PRIVATE, *KEY_IN_BASE64, *KEY_ACROSS_LINES, *_SHAPES)
_PLACES = _expressions(
    "^[0-9]+:",
    *(f"^[0-9]+:{header}" for header in _HEADERS),
    _PRIVATE,
    *(f"{word}{_REST}" for word in KEY_IN_BASE64),
    *KEY_ACROSS_LINES,
    *(f"{before}{shape}{_REST}" for shape in _SHAPES for before in _BEFORE),
)


def places(found: Sequence[str], said: Sequence[str]) -> KeysFound:
    """``found``: ``<line of the diff>:``, with the header that stands there, or followed by what was found in it."""
    shaped: dict[str, None] = {}
    given: dict[str, None] = {}
    files: dict[str, None] = {}
    seen: dict[str, int] = {}
    path, start, old, new, first, at = "", 0, 0, 0, 0, 0
    complete, cut = False, False
    for text in found:
        whole = len(text) < MAX_FOUND_LINE // 4 or len(text.encode("utf-8", "replace")) < MAX_FOUND_LINE
        if number := _NUMBER.match(text):
            at, text = int(number[1]), text[number.end() :]
        if at > start + old + new:  # between the hunks: a header
            if text == _END:
                complete = True
            elif text.startswith("+++ "):
                path = diff_path(text[4:])
            elif hunk := _HUNK.match(text):
                old, first, new = (1 if n is None else int(n) for n in hunk.groups())
                start = at
                if new and _holds_secrets(path):
                    files[short_path(path)] = None
            continue
        if at <= start + old or short_path(path) in files:  # a line that goes; or the whole file is named already
            continue
        into = shaped if is_key_line(text) else given if any(word in text for word in said) else None
        cut = cut or (into is None and not whole)
        place = f"{short_path(path)}:{first + at - start - old - 1}"
        if into is not None and place not in shaped and place not in given and seen.get(path, 0) < PER_FILE:
            seen[path] = seen.get(path, 0) + 1
            into[place] = None
    return KeysFound([*files, *shaped, *given][:KEYS_MAX], complete=complete and not cut)


def _holds_secrets(path: str) -> bool:
    name = PurePosixPath(path).name
    settings = (name == ".env" or name.startswith(".env.")) and not _ENV_EXAMPLE.search(name)
    return settings or _KEY_FILES.match(name) is not None
