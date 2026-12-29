"""Keys and passwords in the agent's change. The user approves a change by its files and its summary, and in the saved
diff a token is masked: nobody would see that a real one is about to be pushed for everyone who can read the repository.
So the places are named. It stays the user's decision: tests are full of tokens that open nothing."""

from __future__ import annotations

import re
from pathlib import PurePosixPath

from codefactory.contracts import KEYS_MAX
from codefactory.core import added_lines, keys_said

PATH_CHARS = 300
_ENV_EXAMPLE = re.compile(r"example|sample|template|dist|default|test|\.ts$|\.js$|\.py$", re.IGNORECASE)
_KEY_FILES = re.compile(r"(?i)^(?:id_(?:rsa|dsa|ecdsa|ed25519)|.*\.(?:p12|pfx|jks|keystore))$")


def keys_in_change(patch: str, masked: str, files: list[str], *, request: str) -> list[str]:
    """Where the change seems to hold a key, as ``path:line`` or ``path``. ``masked``: ``redact_patch(patch)``, which
    has replaced what is a token by its shape. ``request``: a key the user gave there often has no shape of its own;
    that it stands in the code now tells."""
    places: list[str] = []
    for path in files:
        name = PurePosixPath(path.strip('"')).name
        settings = (name == ".env" or name.startswith(".env.")) and not _ENV_EXAMPLE.search(name)
        if settings or _KEY_FILES.match(name):
            places.append(_place(path.strip('"')))
    lines, safe = patch.split("\n"), masked.split("\n")
    said = keys_said(request)
    for added in added_lines(lines):
        if len(places) >= KEYS_MAX:
            break
        line = lines[added.index]
        hidden = added.index < len(safe) and safe[added.index] != line
        if hidden or (said and any(word in line for word in said)):
            place = _place(added.path, added.number)
            if _place(added.path) not in places:  # the whole file is named already
                places.append(place)
    return places[:KEYS_MAX]


def _place(path: str, number: int = 0) -> str:
    path = path if len(path) <= PATH_CHARS else "…" + path[1 - PATH_CHARS :]
    return f"{path}:{number}" if number else path
