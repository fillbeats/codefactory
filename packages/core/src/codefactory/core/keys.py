"""Keys and passwords in what a user asks for ("our key for the mail service is ..."). The agent needs them; the commit
message, the branch's name and the pull request, which repeat the request, must not have them: everyone who can read the
repository reads those, for ever.

A key is told by what stands before it and by how it looks. Both matter: "the key is `checkout.step2.title`" is about a
translation, and "log in with admin / Tr0ub4dor-3" says neither key nor password.
"""

from __future__ import annotations

import base64
import binascii
import re
from collections.abc import Iterator

from codefactory.core.logging import PRIVATE_KEY, REDACTED, redact_tokens

MIN_CHARS = 8
MIN_PASSWORD_CHARS = 6
MAX_CHARS = 4_000
MAX_LISTED = 10
MAX_IN_ONE_RUN = 20
"""How many times "key" and "password" are looked at in one run of text without a space (``a=key&key=...``)."""

_WORD = re.compile(
    r"(?i)(?<!mon)(?<!hot)(?<!tur)(?<!don)"
    r"(?:(?P<password>passwords?|passwd|pwd|passphrases?|passwort|passcode)|(?P<short>(?<![a-z])(?:pass|pw))"
    r"|(?:keys?|tokens?|secrets?|credentials?))(?![a-z0-9])(?:[_\-]\w{1,40})?"
)
_SAYS = re.compile(
    r"[\"'`]{0,2}(?:\s{0,3}(?:[:=]{1,2}|\|)|\s{1,3}(?:is|was|are|were|will be|ist|sind|lautet|lauten)\b\s{0,3}:?)"
)
_SAYS_LATER = re.compile(
    r"\s(?:is|are|was|were|ist|lautet|to|auf|(?:should|must|shall|will|can)\sbe|(?:has|needs)\sto\sbe)\b\s{0,3}:?"
    r"|[:=]>?|->|\u2192"
)
_SAYS_BEFORE = frozenset({"as", "is", "are", "for", "als", "ist", "=", "->", "\u2192"})
"""``Use X as the key``, ``X is our key``."""
_NEAR = 100
"""How far a key may stand from the word: "the password for the admin user of the staging server is ..."."""
_SENTENCE_ENDS = re.compile(r"[.!?](?=\s|$)|\n")
_QUOTES = "\"'`"
_SPACE = re.compile(r"\s")
_RUN = re.compile(rf"\S{{1,{MAX_CHARS}}}")
_AND = re.compile(r"\s{0,3}(?:,|/|&|\b(?:and|or|und|oder)\b)\s{0,3}")
_SIGNS_IN = re.compile(
    r"(?i)\b(?:log(?:ged|s)?[ -]?in|sign(?:ed|s)?[ -]?in|login|credentials?|passwords?|pwd|zugang|anmelde\w*)\b"
)
_CURL_USER = re.compile(r"(?:^|\s)(?:-u|--user)[\s=]{1,3}[\"']?[^\s:\"']{1,100}:(?P<value>[^\s\"']{3,200})")
_ADDRESS = re.compile(
    r"(?P<before>[A-Za-z][A-Za-z0-9+.\-]{1,20}://)(?P<user>[^\s/:@\"'`]{0,300})(?::(?P<password>[^\s/@\"'`]{0,300}))?@"
)
_FENCE = re.compile(r"\s{0,20}```[\w-]{0,20}[ \t]{0,5}\r?\n")
_SCHEME = re.compile(r"(?i)\b(?:bearer|basic)\s{1,3}[\"'`]?(?P<value>[^\s\"'`]{8,4000})")
_LICENCE = re.compile(r"(?:[A-Z0-9]{4,8}-){2,7}[A-Z0-9]{4,8}")
_WHO = re.compile(r"(?i)\b(?:user(?:name)?|login|admin|root|account|e-?mail|benutzer(?:name)?)\b")
_SOMEONE = frozenset({"admin", "administrator", "root", "user", "username", "test", "demo", "guest", "sa"})
_COMMAND = re.compile(
    r"\b(?:mysql\w{0,10}|mariadb[\w-]{0,10}|mongo\w{0,10}|redis-cli|sshpass|(?:docker|podman|helm|az|oc) login)\s"
)
_COMMAND_PASSWORD = re.compile(r"\s-[pa]\s?[\"']?(?P<value>[^\s\"'`-][^\s\"'`]{5,200})")
_LINK = re.compile(r"[a-z]{2,10}://\S*")
_LONG = re.compile(r"(?<![A-Za-z0-9])[A-Za-z0-9]{20,200}(?![A-Za-z0-9])")
_UUID = re.compile(r"(?i)[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
_DIGEST = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
"""A commit or a checksum: people name those, and they belong into code."""
_PUBLIC_LINK = re.compile(
    r"https?://(?:[\w-]{1,60}\.)?(?:figma\.com|docs\.google\.com|drive\.google\.com|notion\.so|github\.com|youtube\.com)/\S*"
)
"""The long word in it is the thing's name. Without it the link leads nowhere."""
# "the token is base64url-encoded", "password: varchar255", "key = process.env.KEY_2": what people say about keys.
_ABOUT = re.compile(
    r"(?i)(?:(?:base\d\d|sha-?\d{1,3}|md5|utf-?\d{1,2}|aes|[rhep]s\d{3}|ed25519|argon2\w{0,2}|bcrypt|pbkdf2|scrypt|x\.?509"
    r"|oauth\d?|(?:var)?char|string|text|int|uuid)(?:[-_()]{0,2}(?:[a-z]+|\d{1,4}))*\)?"
    r"|(?:https?:|process\.|import\.|os\.|env\.|env\[|config\.|settings\.|secrets\.|ENV\[).*)"
)
_NAME_PART = re.compile(r"[A-Za-z]+|[A-Za-z]{3,}\d{1,2}|[A-Za-z]{1,2}\d|v\d{1,3}|\d{1,8}")
_SEPARATORS = re.compile(r"[._:/\\\-+#@()\[\]]+")
_ODD = re.compile(r"[!#$%^&*+=~?@]")
_BASE64 = re.compile(r"[A-Za-z0-9+/_-]{8,4000}={0,2}")
_MAIL = re.compile(r"[\w.+\-]{1,64}@[\w\-]{1,63}(?:\.[\w\-]{1,63}){1,5}")


def keys_said(request: str) -> list[str]:
    """What looks like a key or a password in the user's words, the longest first."""
    found: set[str] = set()
    run_ends = looked = 0
    for word in _WORD.finditer(request):
        if word.start() >= run_ends:
            space = _SPACE.search(request, word.end())
            run_ends, looked = space.start() if space else len(request), 0
        looked += 1
        if looked <= MAX_IN_ONE_RUN:
            found.update(_after(request, word))
    for given in _CURL_USER.finditer(request):
        found.add(given["value"])
    for given in _SCHEME.finditer(request):  # "Authorization: Bearer ..."
        value = _bare(given["value"])
        if looks_like_key(value) or signed_in_with(value):
            found.add(value)
    for command in _COMMAND.finditer(request):
        rest = request[command.end() - 1 : command.end() + 300].partition("\n")[0]
        found.update(v for m in _COMMAND_PASSWORD.finditer(rest) if not _is_variable(v := m["value"]))
    found.update(_in_columns(request))
    for address in _ADDRESS.finditer(request):
        found.update(_strong_in(address))
    start = 0
    for end in [*(e.end() for e in _SENTENCE_ENDS.finditer(request)), len(request)]:
        sentence, start = request[start:end], end
        if _SIGNS_IN.search(sentence):  # "log in with admin / Tr0ub4dor-3"
            words = sentence.split()
            found.update(w for w in map(_bare, words) if looks_random(w) and not _UUID.fullmatch(w))
            found.update(_someones(words))
    for word in _LONG.findall(_PUBLIC_LINK.sub(" ", request)):
        if looks_random(word) and sum(c.isdigit() for c in word) >= 4:
            found.add(word)
    return sorted((v for v in found if v), key=lambda value: (-len(value), value))


def mask_keys(text: str, *, said_in: str = "") -> str:
    """The user's request, or what the agent wrote about it (``said_in``: the request), as others may read it."""
    text = PRIVATE_KEY.sub(REDACTED, text)
    said = dict.fromkeys([*keys_said(text), *keys_said(said_in)])
    text = redact_tokens(text)  # first: a part of a token may be a long word of its own
    for value in said:
        text = text.replace(value, REDACTED)
    # "postgres" in postgres://postgres:postgres@db is a password there, and an ordinary word everywhere else.
    return _ADDRESS.sub(lambda m: f"{m['before']}{m['user']}:{REDACTED}@" if m["password"] else m[0], text)


def strong(value: str) -> bool:
    """Not an ordinary word or name that also stands elsewhere ("postgres", "dev", "password")."""
    return len(value) >= MIN_PASSWORD_CHARS and any(c.isdigit() or _ODD.match(c) for c in value)


def _strong_in(address: re.Match[str]) -> Iterator[str]:
    user, password = address["user"], address["password"] or ""
    if password != user and strong(password):
        yield password
    if not password and looks_random(user):  # https://TOKEN@host, https://TOKEN:@host
        yield user


def _after(text: str, word: re.Match[str]) -> Iterator[str]:
    """The keys that this word ("key", "password") speaks of."""
    password, short = bool(word["password"]), bool(word["short"])

    def fits_word(value: str) -> bool:
        if password or short:
            return _is_password(value) and not (short and _is_name(value))
        return looks_like_key(value) or _is_licence(value)

    yield from _said_before(text, word.start(), password=password)
    said = _SAYS.match(text, word.end())
    if said is not None and short and said[0].strip(_QUOTES + " ")[:1] not in (":", "=", "|"):
        value, _ = _value(text, said.end())  # "the pass is Winter2024!", and not "the pass is over"
        if _mixed(value):
            yield value
        return
    if said is not None:
        at = said.end()
        for _ in range(MAX_LISTED):
            value, at = _value(text, at)
            fits = [v for v in _pieces(value) if fits_word(v)]
            yield from fits
            more = _AND.match(text, at)
            if not fits or more is None:
                return
            at = more.end()
        return
    if short or text[word.end() : word.end() + 1] not in tuple(_QUOTES + " \n\t"):
        return
    value, _ = _value(text, word.end())  # "the key wJalr...", "use the token `q1w2...`"
    quoted = text[word.end() : word.end() + 5].strip(" \n\t*")[:1] in tuple(_QUOTES)
    named = password and (_mixed(value) or (_is_password(value) and looks_like_key(value) and _with_a_name(text, word)))
    named = named or (password and quoted and _is_password(value) and _odd(value))  # "the password `Demo@1234`"
    if _by_itself(value) or (quoted and looks_like_key(value)) or named:
        yield value
        return
    near = text[word.end() : word.end() + _NEAR]
    end = _SENTENCE_ENDS.search(near)
    near = _LINK.sub(lambda m: "x" * len(m[0]), near[: end.start()] if end else near)  # its ":" and "=" say nothing
    for says in _SAYS_LATER.finditer(near):  # "our key for the mail service is ..."
        value, _ = _value(text, word.end() + says.end())
        if _by_itself(value) or (password and looks_like_key(value)):
            yield from _pieces(value)
            return


def _said_before(text: str, at: int, *, password: bool) -> Iterator[str]:
    """``Use X as the API key``, ``X is our key for the maps``."""
    words = text[max(0, at - 2 * _NEAR) : at].split()
    for back in range(1, min(5, len(words))):
        if words[-back].lower() in _SAYS_BEFORE:
            value = _bare(words[-back - 1])
            if _by_itself(value) or (password and looks_like_key(value)):
                yield value
            return
        if words[-back][-1] in ".!?:;,":
            return


def _with_a_name(text: str, word: re.Match[str]) -> bool:
    """``username ci and password ...``, ``--password ...``"""
    before = text[max(0, word.start() - 60) : word.start()]
    return before.endswith("--") or _WHO.search(before) is not None


def _someones(words: list[str]) -> Iterator[str]:
    """In a sentence about signing in: ``ci / Winter2024!``, ``a@example.com and ...``, ``admin:Winter2024!``."""
    for at, word in enumerate(words):
        who, between, value = re.split(r"([/:])", word, maxsplit=1) if re.search(r"\w[/:]\S", word) else ("", "", "")
        if between:
            sure = _bare(who).lower() in _SOMEONE or _MAIL.fullmatch(_bare(who)) is not None
        elif at >= 2:
            who, between, value = _bare(words[at - 2]), words[at - 1].lower(), word
            joined = between in ("and", "with", "und", "mit", "&", ",")
            mail = _MAIL.fullmatch(who) is not None
            sure = between in ("/", ":", "|") or (joined and (mail or (who.lower() in _SOMEONE and _odd(value))))
        else:
            continue
        if sure and strong(value) and looks_like_key(_bare(value)):
            yield _bare(value)


def _in_columns(text: str) -> Iterator[str]:
    """A table whose head says "password" or "key"."""
    columns: dict[int, bool] = {}
    for line in text.split("\n") if "|" in text else ():
        cells = line.strip().strip("|").split("|") if line.count("|") >= 2 else []
        if not cells:
            columns = {}
        elif not columns:
            columns = {n: bool(m["password"]) for n, cell in enumerate(cells) if (m := _WORD.search(cell[:100]))}
        for column, password in columns.items():
            value = _bare(cells[column].strip()) if column < len(cells) else ""
            if value and not _SPACE.search(value) and (_by_itself(value) or (password and looks_like_key(value))):
                yield value


def _by_itself(value: str) -> bool:
    """Its look alone says that it is a key, once something near it speaks of one."""
    if looks_random(value) or _UUID.fullmatch(value) or _is_licence(value):
        return True
    return len(value) >= 30 and _mixed(value) and "://" not in value and not re.search(r"\.[a-z]{2,5}$", value)


def _is_licence(value: str) -> bool:
    """``ABCD-1234-EFGH-5678``"""
    return _LICENCE.fullmatch(value) is not None and any(c.isdigit() for c in value) and any(c.isalpha() for c in value)


def _mixed(value: str) -> bool:
    return looks_like_key(value) and value.lower() != value and value.upper() != value


def _odd(value: str) -> bool:
    return _ODD.search(value) is not None


def signed_in_with(value: str) -> tuple[str, str] | None:
    """The user and the password that npm, Docker and ``Authorization: Basic`` keep in base64."""
    if not _BASE64.fullmatch(value):
        return None
    try:
        text = base64.b64decode(value.replace("-", "+").replace("_", "/") + "=" * (-len(value) % 4)).decode()
    except (binascii.Error, ValueError):
        return None
    user, _, password = text.partition(":")
    return (user, password) if user and password and text.isprintable() and not _SPACE.search(user) else None


def _value(text: str, at: int) -> tuple[str, int]:
    """The next word, or what stands in quotes; and where it ends."""
    if fence := _FENCE.match(text, at):
        at = fence.end()
    while at < len(text) and text[at].isspace():
        at += 1
    if text[at : at + 1] in tuple(_QUOTES):
        end = text.find(text[at], at + 1, at + 1 + MAX_CHARS)
        if end > at + 1 and not _SPACE.search(text, at + 1, end):
            return text[at + 1 : end], end + 1
    run = _RUN.match(text, at)
    value = _bare(run[0]) if run else ""
    return value, at + (run[0].index(value) + len(value) if run and value else 0)


def _bare(word: str) -> str:
    """Without the quotes, brackets and full stops that belong to the sentence."""
    before = ""
    while word != before:
        before = word
        word = word.strip("\"'`\\").rstrip(".,;:!?")
        if word.startswith("**") and word.endswith("**"):
            word = word[2:-2]
        for opens, closes in ("()", "[]", "{}", "<>"):
            if word.endswith(closes) and opens not in word:
                word = word[:-1]
            if word.startswith(opens) and word.endswith(closes) and word.count(opens) == 1:
                word = word[1:-1] if opens in "([" else ""  # {name} and <your password> stand for a value
    return word


def _pieces(value: str) -> list[str]:
    """``value``, and its parts where it may be more than one thing: ``Password=abc123xyz;Database=app``."""
    parts = [_bare(part) for part in re.split(r"[,;&|]", value)] if re.search(r"[,;&|]", value) else []
    return [value, *(part for part in parts if "=" not in part)]


def _is_password(value: str) -> bool:
    if len(value) < MIN_PASSWORD_CHARS or _ABOUT.fullmatch(value) or _is_variable(value) or _MAIL.fullmatch(value):
        return False
    if re.match(r"\A[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+\Z", value) and _is_name(value):  # user2.password
        return False
    return strong(value)


def looks_like_key(value: str) -> bool:
    """Letters and digits, and not a name that a person gave something."""
    return (
        len(value) >= MIN_CHARS
        and any(c.isdigit() for c in value)
        and any(c.isalpha() for c in value)
        and not _ABOUT.fullmatch(value)
        and not _is_variable(value)
        and not _is_name(value)
    )


def looks_random(value: str) -> bool:
    """Letters and digits mixed as nobody names a thing: at least three times from one to the other."""
    if len(value) < MIN_CHARS or "://" in value or value.startswith("#") or _DIGEST.fullmatch(value):
        return False
    if "/" in value and re.search(r"\.[a-z]{2,5}$", value):  # a file
        return False
    turns = len(re.findall(r"(?<=[A-Za-z])(?=[0-9])|(?<=[0-9])(?=[A-Za-z])", value))
    return turns >= 3 and looks_like_key(value)


def _is_name(value: str) -> bool:
    """``checkout.step2.title``, ``user:profile:v2``, ``order_id_2026``: words and small numbers."""
    parts = [part for part in _SEPARATORS.split(value) if part]
    return bool(parts) and all(_NAME_PART.fullmatch(part) for part in parts)


def _is_variable(value: str) -> bool:
    """``$TOKEN_2``, ``${key2}``, ``hash2(password``: code that stands for a value."""
    if value.startswith("{{") or re.search(r"\$[({]|<[a-z][\w-]*>", value):
        return True
    if value.startswith("$"):
        return re.fullmatch(r"\$[A-Z_][A-Z0-9_]*", value) is not None or _is_name(value[1:])
    call = re.match(r"\A([a-z_]{3}[\w.]*)\((?=[A-Za-z_]|\)|$)", value)
    return call is not None and _is_name(call[1])
