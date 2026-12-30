"""Structured logging and redaction.

Call ``configure_logging(settings)`` once at process start. Logs go to stderr so a command's stdout (for example
``cf run --json``) stays machine-readable. ``redact_value`` and ``redact_record`` are the same redaction the logs use;
the runner applies them to stored events and artifacts too. Redaction is a last line of defence: secrets should never
reach a log call in the first place.

What libraries say through Python's own ``logging`` (uvicorn, asyncio, SQLAlchemy, the agent SDK) goes the same way:
those lines carry tracebacks and answers of other servers, which nobody checked for secrets.
"""

import base64
import contextlib
import json
import logging
import re
import sys
import time
from collections.abc import Generator, Iterable, Iterator, Mapping, MutableMapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, TextIO, cast
from urllib.parse import quote

import structlog
from pydantic import BaseModel, SecretBytes, SecretStr
from structlog.typing import EventDict, FilteringBoundLogger, Processor, WrappedLogger

from codefactory.core.patches import added_lines
from codefactory.core.settings import Settings
from codefactory.core.text import printable

REDACTED = "[REDACTED]"

_SECRET_KEY = re.compile(r"key|token|secret|password|authorization", re.IGNORECASE)
# Where a word can begin although a letter or digit stands right before it: an escape in JSON or in Python's repr
# ("TOKEN:\\nghp_..."), a colour of the terminal ("\\x1b[32msk-..."), an encoded address ("token%3Dghp_..."). A letter
# that is not ASCII is no obstacle either (`\b` would be one: Chinese and Japanese text has no spaces).
_BEFORE = (
    r"\\[abefnrtv]",
    r"\\x[0-9A-Fa-f]{2}",
    r"\\u[0-9A-Fa-f]{4}",
    r"%[0-9A-Fa-f]{2}",
    r"\[m",
    r"\[[0-9;]{1}m",
    r"[\[;][0-9]{2}m",
)


def _begins(word: str = "") -> str:
    """Here a word begins; or began, when its first letters ``word`` are matched already. The second is the faster one:
    the regex engine can search for those letters."""
    return rf"(?:(?<![A-Za-z0-9_]{word})|" + "|".join(f"(?<={before}{word})" for before in _BEFORE) + ")"


KEY_WORDS: list[str] = []
"""How the values begin that are tokens by their shape alone: to look for them with something else than Python."""


def _token(word: str, rest: str) -> re.Pattern[str]:
    KEY_WORDS.append(word)
    return re.compile(f"{word}{_begins(word)}{rest}")


# Values that are tokens by their shape alone: safe to replace anywhere, source code included.
_TOKEN_SHAPES: tuple[tuple[re.Pattern[str], str], ...] = (
    (_token("sk-", r"[A-Za-z0-9_\-]{16,}"), REDACTED),
    (_token("[sr]k_(?:live|test)_", r"[A-Za-z0-9]{16,}"), REDACTED),
    (_token("gh[pousr]_", r"[A-Za-z0-9]{20,}"), REDACTED),
    (_token("github_pat_", r"[A-Za-z0-9_]{20,}"), REDACTED),
    (_token("SG\\.", r"[A-Za-z0-9_\-]{16,}\.[A-Za-z0-9_\-]{16,}"), REDACTED),
    (_token("glpat-", r"[A-Za-z0-9_\-]{20,}"), REDACTED),
    (_token("npm_", r"[A-Za-z0-9]{36}(?![A-Za-z0-9_])"), REDACTED),
    (_token("(?:AKIA|ASIA)", r"[0-9A-Z]{16}(?![A-Za-z0-9_])"), REDACTED),
    (_token("xox[abposr]-", r"[A-Za-z0-9\-]{10,}"), REDACTED),
    # Google: what a sign-in gives (short-lived, and the one that renews it), and an application's own secret.
    (_token("ya29\\.", r"[A-Za-z0-9_\-]{20,}"), REDACTED),
    (_token("1//0", r"[A-Za-z0-9_\-]{40,}"), REDACTED),
    (_token("GOCSPX-", r"[A-Za-z0-9_\-]{20,}"), REDACTED),
    (_token("vz_(?:live|test)_", r"[A-Za-z0-9_\-]{20,}"), REDACTED),  # Vizhi
    # A private key in base64, as Kubernetes keeps one: "-----BEGIN ", and then the first letters of "PRIVATE KEY",
    # "RSA PRIVATE KEY", EC, DSA, OPENSSH, ENCRYPTED and PGP. Certificates and public keys begin with other ones.
    (
        _token(
            "LS0tLS1CRUdJTi(?:BQUklWQVRFI|BSU0EgUFJJV|BFQyBQUklWQ|BEU0EgUFJJV|BPUEVOU1NII|BFTkNSWVBUR|BQR1AgUFJJV)",
            r"[A-Za-z0-9+/=_\-]{16,}",
        ),
        REDACTED,
    ),
    # Each run of these characters is looked at once, from its start to its first "eyJ" (see _SECRET_SHAPES).
    (
        re.compile(
            rf"(?<![A-Za-z0-9_\-])((?:(?!eyJ{_begins('eyJ')})[A-Za-z0-9_\-])*+)eyJ"
            r"[A-Za-z0-9_\-]{8,}+\.[A-Za-z0-9_\-]{8,}+\.[A-Za-z0-9_\-]{8,}+"
        ),
        rf"\1{REDACTED}",
    ),
)
KEY_WORDS.append("eyJ")

MIN_BASE64_BYTES = 10


def _in_base64(value: str) -> list[str]:
    """What base64 makes of ``value``, whatever stands before and after it: three forms, for the three places where a
    group of three bytes can begin. The characters that also hold bits of a neighbour are left out."""
    data = value.encode("utf-8", "surrogatepass")
    if len(data) < MIN_BASE64_BYTES:
        return []
    found: list[str] = []
    for before in range(3):
        text = base64.b64encode(bytes(before) + data).decode()[-(-before * 8 // 6) : (before + len(data)) * 8 // 6]
        found += [text, text.replace("+", "-").replace("/", "_")]
    return found


KEY_IN_BASE64 = tuple(dict.fromkeys(_in_base64("PRIVATE KEY")))
"""How "PRIVATE KEY" stands in base64, whatever is before it: a certificate, the curve's parameters, an empty line."""
_BASE64_RUN = re.compile(r"(?<![A-Za-z0-9+/_\-])[A-Za-z0-9+/_\-]{16,}+={0,2}")
_BASE64 = re.compile(r"[A-Za-z0-9+/_\-]++={0,2}")
_HALVES = tuple(dict.fromkeys(half for form in KEY_IN_BASE64 for half in (form[:7], form[-7:])))
"""One of them is still whole when a line ends in the middle of the words. No other text has them."""
KEY_ACROSS_LINES = (
    rf"({'|'.join(form[: n + 1] for form in KEY_IN_BASE64 for n in range(6, len(form) - 1))})[^A-Za-z0-9+/]*$",
    rf"\+[^A-Za-z0-9+/]*({'|'.join(form[-n - 1 :] for form in KEY_IN_BASE64 for n in range(6, len(form) - 1))})",
)
"""For grep and Python: an added line that ends, or begins, in the middle of the words. At least half of them stand
there."""
_ACROSS_LINES = re.compile("|".join(KEY_ACROSS_LINES))
_COLOUR = re.compile(r"\x1b\[[0-9;]{0,20}m")
_NEW_LINE_IN_TEXT = re.compile(r"(?:\\r)?\\n")
_DIGITS = re.compile(r"[0-9]+")
MIN_WRAPPED_AT = 24
PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----.*?(?:-----END [A-Z ]*PRIVATE KEY(?: BLOCK)?-----|\Z)", re.DOTALL
)
_PRIVATE_KEY_BEGIN = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----")
_PRIVATE_KEY_END = re.compile(r"-----END [A-Z ]*PRIVATE KEY(?: BLOCK)?-----")
_SECRET_SHAPES: tuple[tuple[re.Pattern[str], str], ...] = (
    # The word before the value says it is a credential. In free text only: in code the next word is often just
    # code ("token returned by", "var token interface{}").
    (re.compile(rf"(?i){_begins()}(bearer|token|basic)(\s+|%20)[A-Za-z0-9\-._~+/]{{8,}}=*"), rf"\1\2{REDACTED}"),
    (PRIVATE_KEY, REDACTED),
    *_TOKEN_SHAPES,
    # Not in code: a web page's Google key is public, and the page does not work without it.
    (_token("AIza", r"[A-Za-z0-9_\-]{35}"), REDACTED),
    # How Postgres keeps a password: enough to try passwords against. It stands in the statement that sets one.
    (re.compile(r"SCRAM-SHA-256\$[0-9]{1,9}:[A-Za-z0-9+/=$:]+"), REDACTED),
    # name=value / name: value where the name looks secret (WS-2 R-6), e.g. SESSION_API_KEY=..., "api_key": "...", and
    # the same inside JSON that is itself a text: \\"api_key\\": \\"...\\".
    # The value needs 8+ characters and at least one letter, so "max_tokens=4096" or "tokens: 400" stay readable. The
    # backslashes before its closing quote are not part of it: without them the JSON around it would be broken.
    # A name is matched once, from its first character and never given back (`++`): trying every start and every split
    # of "key-key-key-..." took 37 seconds for 4,000 characters, in the event loop all tasks share.
    (
        re.compile(
            r"(?i)(?<![\w\-])(?=[\w\-]*(?:key|token|secret|password|passwd))"
            r"([\w\-]++(?:\\{0,8}[\"'])?+)(\s*+[:=]\s*+)((?:\\{0,8}[\"'])?+)"
            r"(?=[^\s\"',;]*[A-Za-z])(?:[^\s\"',;\\]|\\(?!\\{0,8}[\"'])){8,}+"
        ),
        rf"\1\2\3{REDACTED}",
    ),
)
SAME_LINES = 10
SAME_S = 60.0
SAME_KEPT = 1000
_LEVELS = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40}


_hidden: dict[str, bool] = {}
"""Values this process was told to hide, the longest first. True: as it was given, and not one of its other forms."""


def hide_values(values: Iterable[str]) -> None:
    """Mask these values from now on wherever text is redacted, whatever they look like. For a process that works for
    one user only (the ``codefactory`` command). A value is also hidden as it stands inside JSON or an address, and in
    base64 (``user:token``, as npm keeps it and ``Authorization: Basic`` sends it)."""
    for value in filter(None, values):
        in_json = [json.dumps(value)[1:-1], json.dumps(value, ensure_ascii=False)[1:-1]]
        for form in (*in_json, quote(value, safe=""), *_in_base64(value)):
            _hidden.setdefault(form, False)
        _hidden[value] = True
    longest_first = sorted(_hidden.items(), key=lambda item: len(item[0]), reverse=True)
    _hidden.clear()
    _hidden.update(longest_first)


def hidden_values() -> list[str]:
    """For a search that can look for so many only: first what was given, then its other forms, and the short ones
    before the long. The lines of a certificate are many, and must not push out the token that was given with it."""
    return sorted(_hidden, key=lambda value: (not _hidden[value], len(value)))


def _hide(text: str) -> str:
    for value in _hidden:
        text = text.replace(value, REDACTED)
    return text


def _private_keys_in_base64(text: str) -> str:
    """Without the runs of base64 that hold a private key, on one line or wrapped as ``base64`` does it."""
    if not _may_hold_private_key(text):
        return text
    lines = text.split("\n")
    for at, start, end in reversed(_wrapped_private_keys(lines)):
        lines[at] = lines[at][:start] + REDACTED + lines[at][end:]
    text = "\n".join(lines)
    return _BASE64_RUN.sub(lambda run: REDACTED if _holds_private_key(run[0]) else run[0], text)


def _holds_private_key(text: str) -> bool:
    return any(form in text for form in KEY_IN_BASE64)


def _may_hold_private_key(text: str) -> bool:
    """The same, also when the words stand on two lines."""
    return any(half in text for half in _HALVES)


@dataclass(frozen=True, slots=True)
class _Run:
    """The longest base64 in a line, and what stands before it."""

    line: int
    start: int
    text: str
    before: str
    bare: bool
    """Nothing that has a letter is beside it: it may be one line of several."""


def _runs(lines: Sequence[str]) -> Iterator[_Run | None]:
    """One for each line, also for those that stand inside a text of JSON with ``\\n`` between them. None: an empty
    one."""
    for n, line in enumerate(lines):
        line = _COLOUR.sub(lambda colour: " " * len(colour[0]), line)
        start = 0
        for end, begin in [*((m.start(), m.end()) for m in _NEW_LINE_IN_TEXT.finditer(line)), (len(line), 0)]:
            part = line[start:end]
            longest = max(_BASE64.finditer(part), key=lambda m: m.end() - m.start(), default=None)
            if longest is None:
                yield None
            else:
                before, after = part[: longest.start()], part[longest.end() :]
                closed = after[:1] in ("'", '"')  # whatever comes then is not part of it
                bare = not any(c.isalpha() for c in (before if closed else before + after))
                yield _Run(n, start + longest.start(), longest[0], _DIGITS.sub("0", before.strip()), bare)
            start = begin


def _wrapped_private_keys(lines: Sequence[str]) -> list[tuple[int, int, int]]:
    """Where a private key in base64 stands on several lines, one below the other: line, start and end. However it is
    shown: with line numbers, quoted, in quotes, as a diff, in colours. All lines have the same length but the last,
    which is shorter: what comes after that one is something else."""
    found: list[tuple[int, int, int]] = []
    block: list[_Run] = []
    width, empty = 0, 0

    def end() -> None:
        nonlocal width, empty
        if len(block) > 1 and _holds_private_key("".join(_pieces(block))):
            found.extend((run.line, run.start, run.start + len(run.text)) for run in block)
        block.clear()
        width = empty = 0

    runs = list(_runs(lines))
    for at, run in enumerate(runs):
        if run is None:
            empty += 1
            if empty > 1:
                end()
            continue
        size = len(run.text)
        fits = run.bare and (not width or size <= width) and (len(block) < 2 or run.before == block[-1].before)
        if block and fits:
            # After "key: " the first line may be shorter: then the second one says how long they are.
            if size >= (width or max(MIN_WRAPPED_AT, len(block[0].text))):
                block.append(run)
                width, empty = size, 0
                continue
            last = "".join(_pieces([*block, run]))
            if len(last) % 4 == 0 or at == len(runs) - 1:
                block.append(run)
                end()
                continue
        end()
        if size >= MIN_WRAPPED_AT:
            block.append(run)
            width = size if run.bare else 0
    end()
    return found


def _pieces(block: Sequence[_Run]) -> list[str]:
    """What base64 wrote: in a diff each line has a ``+`` before it, which is a letter of base64 too."""
    marked = all(run.text[0] == "+" for run in block)
    return [run.text[marked:] for run in block]


def redact_tokens(text: str) -> str:
    """Replace only values that are tokens by their shape (sk-, sk_live_, gh*_, github_pat_, AKIA, xox*-, JWTs).
    For source code: the ``name = value`` rule of redact_text would also replace ordinary code (``const key =
    code.trim()`` became ``const key = [REDACTED]``), and its bearer rule prose (``the token [REDACTED] by``)."""
    text = _private_keys_in_base64(_hide(text))
    for pattern, replacement in _TOKEN_SHAPES:
        text = pattern.sub(replacement, text)
    return text


def is_key_line(line: str) -> bool:
    """A token by its shape, a hidden value or the first line of a private key stands in it. ``line``: as in a diff."""
    return (
        redact_tokens(line) != line
        or _PRIVATE_KEY_BEGIN.search(line) is not None
        or (_may_hold_private_key(line) and _ACROSS_LINES.search(line) is not None)
    )


def redact_patch(patch: str) -> str:
    """``redact_tokens`` for a unified diff that must still apply: only added lines are changed (context and removed
    lines are the repository's own text, which ``git apply`` matches exactly), and a private key's lines are each
    replaced, so the hunk keeps its line count. Binary hunks never start with ``+`` and stay as they are."""
    lines = patch.split("\n")
    in_key = False
    last = -1
    added_ones = list(added_lines(lines))
    # What does not follow on another added line is kept apart from it, by a line that is no base64.
    texts: list[str] = []
    places: list[int] = []
    for added in added_ones:
        if places and added.index != places[-1] + 1:
            texts.append(" ")
            places.append(-1)
        texts.append(lines[added.index][1:])
        places.append(added.index)
    if _may_hold_private_key(patch):
        for at, start, end in reversed(_wrapped_private_keys(texts)):
            line = lines[places[at]]
            lines[places[at]] = line[: start + 1] + REDACTED + line[end + 1 :]
    for added in added_ones:
        line = lines[added.index]
        in_key = in_key and added.index == last + 1
        last = added.index
        if in_key or _PRIVATE_KEY_BEGIN.search(line):
            in_key = not _PRIVATE_KEY_END.search(line)
            lines[added.index] = "+" + REDACTED
            continue
        lines[added.index] = "+" + redact_tokens(line[1:])  # "+" is a letter of base64: it would go with the key
    return "\n".join(lines)


def redact_text(text: str) -> str:
    """Replace anything shaped like a bearer token or a well-known API key in free text."""
    text = _private_keys_in_base64(_hide(text))
    for pattern, replacement in _SECRET_SHAPES:
        text = pattern.sub(replacement, text)
    return text


def redact_value(value: object, *, key: str | None = None) -> object:
    """Return a redacted copy of ``value``.

    - Secret types are always replaced.
    - Under a key that looks secret (``key|token|secret|password|authorization``), text is replaced. Numbers and
      booleans are kept, so counters such as ``prompt_tokens`` survive.
    - Text anywhere is scanned for bearer-shaped values.
    - Mappings, sequences and Pydantic models are walked recursively.
    """
    if isinstance(value, SecretStr | SecretBytes):
        return REDACTED
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json")
    secret_key = key is not None and _SECRET_KEY.search(key) is not None
    if isinstance(value, str | bytes):
        if secret_key:
            return REDACTED
        return redact_text(value) if isinstance(value, str) else value
    if isinstance(value, Mapping):
        mapping = cast(Mapping[object, object], value)
        return {k: redact_value(v, key=str(k)) for k, v in mapping.items()}
    if isinstance(value, list | tuple | set | frozenset):
        items = cast(list[object], list(cast(Any, value)))
        return [redact_value(item, key=key) for item in items]
    return value


def redact_record(record: Mapping[str, Any]) -> dict[str, Any]:
    """Redact a raw record (an event's data, a raw SDK event) for storage."""
    return {k: redact_value(v, key=k) for k, v in record.items()}


def _redact_processor(_logger: WrappedLogger, _method: str, event_dict: EventDict) -> EventDict:
    return cast(MutableMapping[str, Any], redact_record(event_dict))


class _Stderr:
    """Where log lines go, as long as somebody is there to read them. A terminal that was closed, a pipe without a
    reader or a full disk makes each write fail, and a line is often written in the middle of an error's clean-up:
    raised there, it would leave the task's sandbox running. So the line is lost, and nothing else."""

    def __init__(self, stream: TextIO) -> None:
        self._stream = stream

    def write(self, text: str) -> int:
        with contextlib.suppress(OSError, ValueError):  # ValueError: the stream was closed in this process
            self._stream.write(text)
        return len(text)

    def flush(self) -> None:
        with contextlib.suppress(OSError, ValueError):
            self._stream.flush()


def _short_error(_logger: WrappedLogger, _method: str, event_dict: EventDict) -> EventDict:
    """The error itself instead of the way it took through the code: for a command whose user did not write it."""
    exc_info = event_dict.pop("exc_info", None)
    if exc_info:
        error = exc_info if isinstance(exc_info, BaseException) else sys.exc_info()[1]
        if isinstance(exc_info, tuple):
            error = cast(tuple[object, BaseException | None, object], exc_info)[1]
        if error is not None:
            event_dict["error"] = f"{type(error).__name__}: {str(error)[:300]}"
    return event_dict


def _printable_errors(_logger: WrappedLogger, _method: str, event_dict: EventDict) -> EventDict:
    """An error's text is printed line by line as it is, unlike every other value: what another server or a repository
    put in there could clear the terminal and write its own text."""
    for name in ("exception", "stack"):
        if isinstance(event_dict.get(name), str):
            event_dict[name] = printable(event_dict[name])
    return event_dict


def configure_logging(settings: Settings, *, tracebacks: bool = True) -> None:
    """Configure structlog for this process. Safe to call again (tests, CLI re-entry). ``tracebacks`` False: errors
    are one line, without the code they came from."""
    _write_as(settings.log_format, _LEVELS[settings.log_level], tracebacks=tracebacks)
    root = logging.getLogger()
    for handler in [h for h in root.handlers if _writes_to_console(h)]:
        root.removeHandler(handler)
    root.addHandler(LibraryLogs())


def _write_as(log_format: str, level: int, *, tracebacks: bool) -> None:
    processors: list[Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.format_exc_info if tracebacks else _short_error,
        _redact_processor,
    ]
    if log_format == "json":
        processors.append(structlog.processors.JSONRenderer())
    else:
        processors += [_printable_errors, structlog.dev.ConsoleRenderer(colors=sys.stderr.isatty())]
    structlog.configure(
        processors=processors,
        wrapper_class=structlog.make_filtering_bound_logger(level),
        logger_factory=structlog.PrintLoggerFactory(file=cast(TextIO, _Stderr(sys.stderr))),
        cache_logger_on_first_use=False,
    )


def _writes_to_console(handler: logging.Handler) -> bool:
    """Ours from an earlier call, or one a library put there when it was imported (the agent SDK does)."""
    streams = (sys.stdout, sys.stderr, sys.__stdout__, sys.__stderr__)
    return (
        isinstance(handler, LibraryLogs) or hasattr(handler, "console") or getattr(handler, "stream", None) in streams
    )


class LibraryLogs(logging.StreamHandler[Any]):
    """Writes what libraries log through ``logging`` the way our own lines are written: same format, redacted.

    A ``StreamHandler`` because the agent SDK, imported later, adds its own handler unless it finds one of these.

    The same line is written ``SAME_LINES`` times in ``SAME_S`` and then counted: uvicorn has one for every request it
    cannot read, and anyone can send a thousand a second."""

    def __init__(self) -> None:
        super().__init__()
        self._seen: dict[tuple[object, ...], tuple[float, int]] = {}  # line -> when it was first written, how often

    def _repeated(self, record: logging.LogRecord) -> int | None:
        """How often this line was left out since it was last written; None when it is left out now."""
        error, trace = (record.exc_info[0], record.exc_info[2]) if record.exc_info else (None, None)
        while trace is not None and trace.tb_next is not None:
            trace = trace.tb_next
        line = (record.name, record.levelno, str(record.msg)[:500], error, trace and trace.tb_lineno)
        now = time.monotonic()
        since, times = self._seen.get(line, (now, 0))
        if now - since < SAME_S and times >= SAME_LINES:
            self._seen[line] = (since, times + 1)
            return None
        if now - since >= SAME_S:
            left_out, since, times = max(times - SAME_LINES, 0), now, 0
        else:
            left_out = 0
        if line not in self._seen and len(self._seen) >= SAME_KEPT:
            self._seen.clear()  # a library that writes changing text into the line itself
        self._seen[line] = (since, times + 1)
        return left_out

    def emit(self, record: logging.LogRecord) -> None:
        try:
            left_out = self._repeated(record)
            if left_out is None:
                return
            more = {"left_out": left_out} if left_out else {}
            log = structlog.get_logger().bind(logger=record.name)
            log.log(
                _level(record.levelno), "library_log", message=record.getMessage(), exc_info=record.exc_info, **more
            )
        except Exception as error:
            # logging's own way would print the message and its values as they are.
            _Stderr(sys.stderr).write(f"a log line of {record.name} could not be written: {type(error).__name__}\n")


def _level(number: int) -> int:
    """The nearest level structlog has a name for: libraries make up levels of their own."""
    return max((level for level in (*_LEVELS.values(), logging.CRITICAL) if level <= number), default=logging.DEBUG)


def get_logger(name: str) -> FilteringBoundLogger:
    """A logger that carries ``logger=<name>`` on every line. Lazy: it follows ``configure_logging`` even when it was
    made at import time, before the process configured logging (the ``codefactory`` command's quiet default)."""
    return cast(FilteringBoundLogger, _NamedLogger(name))


class _NamedLogger:
    """Resolves structlog's configuration at each call (``logger`` cannot be a lazy initial value: it is the name of
    one of ``structlog.get_logger``'s own parameters)."""

    __slots__ = ("_name",)

    def __init__(self, name: str) -> None:
        self._name = name

    def __getattr__(self, attr: str) -> Any:
        if not structlog.is_configured():
            # structlog's own way hides nothing, and shows each local variable of a crash: keys and tokens too.
            _write_as("console", _LEVELS["INFO"], tracebacks=True)
        return getattr(structlog.get_logger().bind(logger=self._name), attr)


@contextmanager
def log_context(
    *, task_id: str | None = None, sandbox_id: str | None = None, machine_id: str | None = None
) -> Generator[None]:
    """Bind ``task_id``, ``sandbox_id`` and ``machine_id`` to every log line in this context (also across
    ``await``)."""
    pairs = (("task_id", task_id), ("sandbox_id", sandbox_id), ("machine_id", machine_id))
    values = {k: v for k, v in pairs if v is not None}
    with structlog.contextvars.bound_contextvars(**values):
        yield
