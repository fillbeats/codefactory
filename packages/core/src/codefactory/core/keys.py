"""Keys and passwords in what a user asks for ("our key for the mail service is ..."). The agent needs them; the commit
message, the branch's name and the pull request, which repeat the request, must not have them: everyone who can read the
repository reads those, for ever."""

from __future__ import annotations

import re

from codefactory.core.logging import PRIVATE_KEY, REDACTED, redact_tokens

MIN_CHARS = 8
MAX_CHARS = 200
# A name and its value: "API_KEY=...", "the password is ...", "token: ...", "use the key `...`". The value is told from
# an ordinary word ("the token is expired", "key: value") by the digit in it.
_NAMED = re.compile(
    r"(?i)(?:key|token|secret|password|passwd|passphrase|credentials?)\b[\"'`]{0,2}"
    r"(?:\s{0,3}[:=]|\s{1,3}(?:is|was|are|will be)\b\s{0,3}:?|(?=\s{1,3}[\"'`]))\s{0,3}"
    rf"[\"'`]{{0,2}}(?P<value>[^\s\"'`,;<>()]{{{MIN_CHARS},{MAX_CHARS}}})"
)
_IN_ADDRESS = re.compile(rf"[A-Za-z][A-Za-z0-9+.\-]{{1,20}}://[^\s/:@]{{0,100}}:(?P<value>[^\s/@]{{3,{MAX_CHARS}}})@")
# Any other long run of letters and digits. Not a commit or a checksum: people name those, and they belong into code.
_LONG = re.compile(rf"(?<![A-Za-z0-9])[A-Za-z0-9]{{20,{MAX_CHARS}}}(?![A-Za-z0-9])")
_DIGEST = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
# "the token is base64url-encoded", "key = process.env.KEY_2": words with a digit in them that people say of keys.
_ABOUT_KEYS = re.compile(
    r"(?i)(?:base\d|sha-?\d|md5|utf-?\d|aes|[rhep]s\d{3}|ed25519|argon2|bcrypt|pbkdf2|scrypt|x\.?509|oauth|https?:"
    r"|\$|\{|process\.|import\.|os\.|env\.|env\[|config\.|settings\.|secrets\.)"
)


def keys_said(request: str) -> list[str]:
    """What looks like a key or a password in the user's words, the longest first."""
    found: set[str] = set()
    for match in _NAMED.finditer(request):
        value = match["value"].rstrip(".:!?")
        mixed = any(c.isdigit() for c in value) and any(c.isalpha() for c in value)
        if len(value) >= MIN_CHARS and mixed and not _ABOUT_KEYS.match(value):
            found.add(value)
    found.update(match["value"] for match in _IN_ADDRESS.finditer(request))
    for word in _LONG.findall(request):
        digits = sum(c.isdigit() for c in word)
        if digits >= 4 and len(word) - digits >= 4 and not _DIGEST.fullmatch(word):
            found.add(word)
    return sorted(found, key=lambda value: (-len(value), value))


def mask_keys(text: str, *, said_in: str = "") -> str:
    """The user's request, or what the agent wrote about it (``said_in``: the request), as others may read it."""
    text = PRIVATE_KEY.sub(REDACTED, text)
    for value in dict.fromkeys([*keys_said(text), *keys_said(said_in)]):
        text = text.replace(value, REDACTED)
    return redact_tokens(text)
