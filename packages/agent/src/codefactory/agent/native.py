"""Native CLI agents (D-42): a coding CLI (Codex CLI) is the whole agent, with its own tools, inside the sandbox.

The CLI signs in with this machine's CLI login, copied into the sandbox for the run. What protects it:

- Only what the CLI needs to sign in is copied, never its refresh token (the copy cannot renew or rotate the login on
  this machine; it lapses with its access token), and never the CLI's other files (history, config, memories).
- The copy goes into a fresh 0700 folder in memory (``/dev/shm``), never onto the container's disk, after the
  repository is in place and before anything the agent runs exists.
- It is deleted as soon as the CLI has started (the CLI keeps it in memory), so the agent's own commands, and the
  code it writes or installs, find no login file. Account-linked features (apps, plugins, memories) are switched off.
- Before the login is gone for good, the repository is searched for it: a change that holds it is never delivered.
- When the run ends (finished, failed, cancelled or timed out) the CLI's processes are stopped and the folder is
  removed, and checked to be gone, before ``wait`` returns: the checks and a live app never run next to it. If the
  removal fails the run fails.
- Events are scrubbed of the login's values before they leave the session.

Nothing here imports the OpenHands SDK; ``native_engine`` wires it to the sandbox.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import re
import shlex
import time
import uuid
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol, cast

from codefactory.agent.exact import read_exactly
from codefactory.agent.mapping import Mapped, output_tail, short_line
from codefactory.agent.types import AgentEvent, AgentOutcome, AgentWorkspace, OutcomeKind, as_count
from codefactory.contracts import ErrorInfo, Limits, TaskEventKind
from codefactory.core import AgentError, ConfigError, get_logger, redact_text
from codefactory.core.event_limits import MAX_EVENTS_PER_RUN
from codefactory.core.text import parse_json

log = get_logger(__name__)

HOME_ROOT = "/dev/shm"  # noqa: S108 - a folder inside the sandbox (memory-backed), not on this machine
POLL_S = 1.0
LOGIN_MARGIN_S = 15 * 60  # the login must outlive the task's time limit by this much
FRAGMENT_CHARS = 32  # how much of each secret the leak search looks for (a fragment cannot sign in)
READ_CAP_BYTES = 2_000_000  # events read per look
POLL_FAILURES = 6  # looks that fail in a row, each after twice the wait of the one before: about a minute
_STARTED_AT = "LC_ALL=C ps -o lstart="  # when a process began: with its number, which process it is

# Told to a native CLI after the task prompt: the prompt names Code Factory's own tools in places.
NATIVE_NOTE = """\
You are running as the Codex CLI with your own tools, inside Code Factory's sandbox. Where these instructions say:
- "the file editor": use your own file tools (apply_patch) or the shell;
- "view each screenshot with the file editor": open the .jpg with your image viewer tool (view_image);
- "call the finish tool": end your turn with your final message, starting it with `QUESTION:` or `INCOMPLETE:` when
  those apply.
Your shell and the commands these instructions name (cf-...) are available; use them. Do not look for, print or copy
any credentials or login files: there are none for you to use."""

# Codex's config for the run: its own login file, no approvals (the container is the sandbox), and nothing linked to
# the user's account.
CODEX_CONFIG = """\
cli_auth_credentials_store = "file"
approval_policy = "never"
sandbox_mode = "danger-full-access"

[history]
persistence = "none"

[features]
apps = false
plugins = false
remote_plugin = false
memories = false
external_agent_memory_import = false
"""

_TOOL_ITEMS = ("command_execution", "file_change", "mcp_tool_call", "web_search", "tool_call")
# Codex reports each shell command twice: the command (command_execution) and the wrapper tool that ran it, a
# tool_call named "exec". Counting both halved the step limit (a run_app task stopped after 12 of its 25 steps).
_WRAPPER_TOOLS = ("exec",)


def is_step(item: Mapping[str, Any]) -> bool:
    """Whether a completed Codex item is one of the agent's steps (a command, a file change, another tool)."""
    itype = item.get("type")
    if itype == "tool_call" and item.get("tool") in _WRAPPER_TOOLS:
        return False
    return itype in _TOOL_ITEMS


# --------------------------------------------------------------------------------------------- the login


@dataclass(frozen=True, slots=True)
class StagedLogin:
    """What goes into the sandbox for one run: files by path relative to the CLI's home, and the secret values in
    them (to scrub and to search for). Never logged."""

    files: Mapping[str, bytes]
    secrets: tuple[str, ...]
    expires_at: datetime | None = None

    def __repr__(self) -> str:
        return f"StagedLogin(files={sorted(self.files)}, secrets=<{len(self.secrets)} hidden>)"


class NativeLogins(Protocol):
    """Where a native CLI's login comes from."""

    async def login(self, cli: str, *, needed_s: float) -> StagedLogin:
        """The login for ``cli``, valid for at least ``needed_s`` more seconds. Raises ``AgentError``
        (``native_not_logged_in``, ``native_login_expiring``)."""
        ...


class HostCliLogins:
    """This machine's CLI logins: the Codex CLI's ``auth.json`` (ChatGPT sign-in)."""

    def __init__(self, *, codex_home: Path | None = None, clock: Callable[[], float] = time.time) -> None:
        self._codex_home = codex_home or Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        self._clock = clock

    async def login(self, cli: str, *, needed_s: float) -> StagedLogin:
        if cli != "codex":
            raise ConfigError("native_cli_unknown", f"There is no native login for {cli!r}.")
        return await asyncio.to_thread(self._codex, needed_s)

    def _codex(self, needed_s: float) -> StagedLogin:
        path = self._codex_home / "auth.json"
        try:
            auth = parse_json(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise AgentError(
                "native_not_logged_in", "The Codex CLI is not signed in on the Code Factory server (no auth.json)."
            ) from error
        tokens = auth.get("tokens") if isinstance(auth, dict) else None
        access = tokens.get("access_token") if isinstance(tokens, dict) else None
        if not isinstance(access, str) or not access:
            raise AgentError(
                "native_not_logged_in", "The Codex CLI on the Code Factory server is not signed in with ChatGPT."
            )
        tokens = cast(dict[str, Any], tokens)
        expires = jwt_expiry(access)
        now = self._clock()
        if expires is not None and expires - now < needed_s + LOGIN_MARGIN_S:
            minutes = max(0, int((expires - now) // 60))
            raise AgentError(
                "native_login_expiring",
                f"The Codex login on the Code Factory server expires in {minutes} min, too soon for this task. Open "
                "Codex on that machine (the app, the IDE extension or `codex`) so it renews the login, then try again.",
            )
        secrets = tuple(
            v for v in (access, tokens.get("id_token"), tokens.get("refresh_token")) if isinstance(v, str) and v
        )
        copy: dict[str, Any] = {
            **cast(dict[str, Any], auth),
            # No refresh token: the copy can never renew (and so rotate) the login of this machine. Marked as just
            # refreshed so the CLI does not try to.
            "tokens": {**tokens, "refresh_token": ""},
            "last_refresh": datetime.fromtimestamp(now, UTC).isoformat().replace("+00:00", "Z"),
        }
        return StagedLogin(
            files={"auth.json": json.dumps(copy).encode()},
            secrets=secrets,
            expires_at=datetime.fromtimestamp(expires, UTC) if expires is not None else None,
        )


def jwt_expiry(token: str) -> float | None:
    """The ``exp`` claim of a JWT (not verified: only to tell when it lapses), or None."""
    parts = token.split(".")
    if len(parts) != 3:
        return None
    try:
        payload = parse_json(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    except (ValueError, TypeError):
        return None
    exp = payload.get("exp") if isinstance(payload, dict) else None
    return float(exp) if isinstance(exp, int | float) and abs(exp) < 1e12 else None


class Scrubber:
    """Replaces a login's values (whole, or a long enough part of them) with ``[redacted]``."""

    def __init__(self, secrets: tuple[str, ...]) -> None:
        self._needles = sorted({s for s in secrets if len(s) >= 8}, key=len, reverse=True)
        self._fragments = {s[-FRAGMENT_CHARS:] for s in self._needles if len(s) >= 2 * FRAGMENT_CHARS}

    def text(self, value: str) -> str:
        for needle in self._needles:
            value = value.replace(needle, "[redacted]")
        for fragment in self._fragments:
            value = value.replace(fragment, "[redacted]")
        return value

    def value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, dict):
            return {k: self.value(v) for k, v in cast(dict[str, Any], value).items()}
        if isinstance(value, list):
            return [self.value(v) for v in cast(list[Any], value)]
        return value

    @property
    def fragments(self) -> list[str]:
        return sorted(self._fragments)


# --------------------------------------------------------------------------------------------- Codex's events


def _line(text: str) -> str:
    return " ".join(redact_text(text).split())


def map_codex_event(event: Mapping[str, Any]) -> list[Mapped]:
    """One ``codex exec --json`` event in Code Factory's vocabulary. Never raises; unknown events map to nothing."""
    kind = event.get("type")
    item = event.get("item")
    item = cast(dict[str, Any], item) if isinstance(item, dict) else {}
    itype = item.get("type")
    ref = {"item_id": item.get("id")}
    if kind == "item.started" and itype == "command_execution":
        command = str(item.get("command") or "")
        return [
            Mapped(TaskEventKind.command, _line(command) or "(empty command)", {**ref, "command": redact_text(command)})
        ]
    if kind != "item.completed":
        if kind in ("turn.failed", "error"):
            error = event.get("error")
            message = cast(dict[str, Any], error).get("message") if isinstance(error, dict) else event.get("message")
            return [
                Mapped(TaskEventKind.error, _line(str(message or "Codex stopped with an error.")), {"source": "codex"})
            ]
        return []
    if itype == "agent_message":
        text = str(item.get("text") or "")
        return [Mapped(TaskEventKind.agent_message, _line(text))] if text.strip() else []
    if itype == "command_execution":
        output = str(item.get("aggregated_output") or "")
        code = item.get("exit_code")
        summary = f"exit {code}" if isinstance(code, int) else str(item.get("status") or "finished")
        last = next((short_line(ln.strip()) for ln in reversed(output.splitlines()) if ln.strip()), "")
        return [
            Mapped(
                TaskEventKind.command_output,
                _line(f"{summary} · {last}" if last else summary),
                {**ref, "exit_code": code, "timed_out": False, "output_tail": output_tail(output)},
            )
        ]
    if itype == "file_change":
        changes = item.get("changes")
        out: list[Mapped] = []
        for change in cast(list[Any], changes) if isinstance(changes, list) else []:
            if not isinstance(change, dict):
                continue
            change = cast(dict[str, Any], change)
            path = str(change.get("path") or "")
            op = {"add": "created", "delete": "deleted", "update": "edited"}.get(str(change.get("kind")), "edited")
            out.append(Mapped(TaskEventKind.file_edit, _line(f"{op} {path}"), {**ref, "path": path, "op": op}))
        return out
    if itype == "todo_list":
        todos = item.get("items")
        todos = cast(list[Any], todos) if isinstance(todos, list) else []
        done = sum(1 for t in todos if isinstance(t, dict) and cast(dict[str, Any], t).get("completed"))
        return [Mapped(TaskEventKind.plan, f"{done} of {len(todos)} steps done", {"done": done, "total": len(todos)})]
    if itype == "tool_call" and item.get("tool") in _WRAPPER_TOOLS:
        return []  # the command itself is already reported
    if itype in ("mcp_tool_call", "web_search", "tool_call"):
        name = item.get("tool") or item.get("query") or item.get("name") or itype
        return [Mapped(TaskEventKind.other, _line(f"used {name}"), ref)]
    if itype == "error":
        return [Mapped(TaskEventKind.error, _line(str(item.get("message") or "Codex reported an error.")), ref)]
    return []


def _error_for(message: str) -> ErrorInfo:
    low = message.lower()
    if "not logged in" in low or "401" in low or "unauthorized" in low or "sign in" in low:
        return ErrorInfo(
            code="native_login_failed",
            message="Codex could not sign in with the Code Factory server's login: sign in to Codex again there.",
        )
    if "usage limit" in low or "rate limit" in low or "quota" in low:
        return ErrorInfo(code="model_quota", message=f"Codex hit a usage limit of the ChatGPT plan: {message[:300]}")
    return ErrorInfo(code="native_cli_failed", message=f"Codex stopped: {message[:400]}")


# --------------------------------------------------------------------------------------------- the session


@dataclass(slots=True)
class _Run:
    pid: str = ""
    began: str = ""  # when that process started
    offset: int = 0
    skipping: bool = False  # inside a line that is too long to read
    login_removed: bool = False
    turn_completed: bool = False
    failure: str | None = None
    last_message: str | None = None
    iterations: int = 0
    events: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    exit_code: int | None = None
    over_limit: bool = False
    seen: set[str] = field(default_factory=lambda: set())


class NativeCodexSession:
    """``AgentSession`` for the Codex CLI in the sandbox: ``codex exec --json``, run in the background, its event
    stream read from a file in the run's private folder. Another CLI overrides what is said to and read from it."""

    label = "Codex"

    def __init__(
        self,
        *,
        workspace: AgentWorkspace,
        login: StagedLogin,
        model: str,
        effort: str | None,
        limits: Limits,
        codex: str = "codex",
        home_root: str = HOME_ROOT,
        poll_s: float = POLL_S,
    ) -> None:
        self._ws = workspace
        self._login = login
        self._scrub = Scrubber(login.secrets)
        self._model = model
        self._effort = effort
        self._limits = limits
        self._codex = codex
        self._home = f"{home_root.rstrip('/')}/cf-native-{uuid.uuid4().hex}"
        self._poll_s = poll_s
        self._queue: asyncio.Queue[AgentEvent | None] = asyncio.Queue()
        self._run = _Run()
        self._task: asyncio.Task[AgentOutcome] | None = None
        self._stop = asyncio.Event()  # cancelled or closed
        self._cleaned = False
        self._cleanup_lock = asyncio.Lock()

    # ------------------------------------------------------------------ AgentSession

    async def start(self, *, prompt: str, wrap_up: str | None = None, require_finish: bool = False) -> None:
        if self._task is not None:
            raise AgentError("already_started", "The agent was already started.")
        try:
            await self._stage(f"{prompt.rstrip()}\n\n{self._note()}\n")
            await self._launch()
        except BaseException:
            await self._cleanup()
            raise
        self._task = asyncio.create_task(self._follow())

    def events(self) -> AsyncIterator[AgentEvent]:
        return self._iter_events()

    async def wait(self) -> AgentOutcome:
        if self._task is None:
            raise AgentError("not_started", "The agent was not started.")
        return await asyncio.shield(self._task)

    @property
    def _cancelled(self) -> bool:
        return self._stop.is_set()

    async def cancel(self) -> None:
        self._stop.set()
        await self._stop_processes()

    async def close(self) -> None:
        self._stop.set()
        if self._task is not None and not self._task.done():
            await self._stop_processes()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.shield(self._task), timeout=30)
        await self._cleanup()
        self._queue.put_nowait(None)

    # ------------------------------------------------------------------ steps

    async def _sh(self, command: str, *, timeout_s: float = 60) -> tuple[bool, str]:
        result = await self._ws.execute(command, cwd=self._ws.workdir, timeout_s=timeout_s)
        return result.exit_code == 0 and not result.timed_out, result.stdout

    async def _stage(self, prompt: str) -> None:
        home = shlex.quote(self._home)
        made, _ = await self._sh(f"umask 077 && mkdir -m 700 {home}")
        if not made:
            raise AgentError("native_setup_failed", "Could not prepare the native agent's folder in the sandbox.")
        for rel, data in {
            **self._login.files,
            **self._config_files(),
            "prompt.md": prompt.encode(),
        }.items():
            await self._ws.upload(data, f"{self._home}/{rel}")
        locked, _ = await self._sh(f"chmod 600 {home}/* && chmod 700 {home}")
        if not locked:
            raise AgentError("native_setup_failed", "Could not protect the native agent's login in the sandbox.")

    def _note(self) -> str:
        return NATIVE_NOTE

    def _config_files(self) -> dict[str, bytes]:
        return {"config.toml": CODEX_CONFIG.encode()}

    def _command(self, home: str) -> str:
        """The shell words that run the CLI, its prompt on standard input. ``home``: the run's folder, quoted."""
        args = [
            shlex.quote(self._codex), "exec", "--json", "--skip-git-repo-check", "--sandbox", "danger-full-access",
            "-m", shlex.quote(self._model),
        ]  # fmt: skip
        if self._effort:
            args += ["--effort", shlex.quote(self._effort)]
        return f"CODEX_HOME={home} {' '.join(args)} -"

    async def _launch(self) -> None:
        home = shlex.quote(self._home)
        # ``began`` before ``pid``: whoever sees the number can also read when that process started.
        inner = (
            f"{_STARTED_AT} -p $$ > {home}/began 2>/dev/null; echo $$ > {home}/pid; "
            f"{self._command(home)} < {home}/prompt.md "
            f"> {home}/events.jsonl 2> {home}/stderr.txt; echo $? > {home}/exit"
        )
        # Its own process group, so that stopping it stops the CLI and everything it started, and only that. A Mac has
        # no setsid: there the shell gives each job its own group.
        launcher = (
            f"( if command -v setsid >/dev/null 2>&1; then exec setsid sh -c {shlex.quote(inner)}; "
            f"else set -m; sh -c {shlex.quote(inner)} & fi ) </dev/null >/dev/null 2>&1 &"
        )
        started, _ = await self._sh(launcher)
        if not started:
            raise AgentError("native_start_failed", f"Could not start {self.label} in the sandbox.")
        for _ in range(100):
            ok, out = await self._sh(f"cat {home}/pid 2>/dev/null && cat {home}/began")
            pid, _, began = out.partition("\n")
            if ok and re.fullmatch(r"[0-9]{1,10}", pid) and int(pid) > 1:
                self._run.pid, self._run.began = pid, began.strip()
                return
            await asyncio.sleep(0.1)
        raise AgentError("native_start_failed", f"{self.label} did not start in the sandbox.")

    async def _follow(self) -> AgentOutcome:
        try:
            await self._watch()
            if self._run.over_limit:
                await self._stop_processes()
            if not self._run.turn_completed and self._run.failure is None and not self._cancelled:
                # It exited without finishing its turn: its own last words say why (not signed in, say).
                _, tail = await self._sh(f"tail -c 800 {shlex.quote(self._home)}/stderr.txt 2>/dev/null; true")
                lines = [
                    ln.strip() for ln in tail.splitlines() if ln.strip() and not ln.startswith("Reading additional")
                ]
                if lines:
                    self._run.failure = self._scrub.text(lines[-1])
            leaked = await self._leak_check()
            outcome = self._outcome(leaked)
        except Exception as error:
            code = error.code if isinstance(error, AgentError) else "native_cli_failed"
            log.warning("native_follow_failed", error=type(error).__name__, code=code)
            message = error.message if isinstance(error, AgentError) else f"Lost track of {self.label} in the sandbox."
            outcome = AgentOutcome(
                kind=OutcomeKind.error,
                summary=None,
                error=ErrorInfo(code=code, message=message),
                model=self._model,
            )
        if not await self._cleanup():
            outcome = AgentOutcome(
                kind=OutcomeKind.error,
                summary=None,
                error=ErrorInfo(
                    code="native_login_cleanup_failed",
                    message="Could not remove the CLI login from the sandbox; the run was stopped.",
                ),
                model=self._model,
            )
        self._queue.put_nowait(None)
        return outcome

    async def _watch(self) -> None:
        """Until the CLI has ended, was cancelled or did too much. One look that fails (a sandbox with a lot to do, a
        break in the connection) does not end a run: only several in a row do."""
        failures = 0
        while not self._cancelled:
            try:
                if await self._poll() or self._run.over_limit:
                    return
                failures = 0
            except Exception as error:
                failures += 1
                log.warning("native_poll_failed", error=type(error).__name__, failures=failures)
                if failures >= POLL_FAILURES:
                    raise AgentError("native_poll_failed", f"Lost track of {self.label} in the sandbox.") from error
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), self._poll_s * 2**failures)

    async def _poll(self) -> bool:
        """Reads the new events; True when the CLI has exited (everything it wrote was read)."""
        home, run = shlex.quote(self._home), self._run
        while True:
            # Whether it has ended first: then what is read after that is all there is.
            look = await read_exactly(
                self._ws,
                f"if [ -f {home}/exit ]; then echo DONE $(head -c 20 {home}/exit); else echo RUNNING; fi; "
                f"tail -c +{run.offset + 1} {home}/events.jsonl 2>/dev/null || true",
                max_bytes=READ_CAP_BYTES,
                cwd=self._ws.workdir,
                timeout_s=60,
            )
            status, first, body = look.data.partition(b"\n")
            if not look.ok or not first:
                raise AgentError("native_poll_failed", f"Could not read {self.label}'s progress.")
            lines, end, rest = body.rpartition(b"\n")
            if end:
                run.offset += len(lines) + 1
                for line in lines.split(b"\n"):
                    if run.skipping:  # the end of a line that was too long
                        run.skipping = False
                        continue
                    await self._take(line.decode("utf-8", errors="replace"))
                    if run.over_limit:
                        return False
            elif look.cut:  # one line longer than a look: nothing that is shown is that large
                log.warning("native_event_too_long", bytes=len(body))
                run.offset += len(body)
                run.skipping = True
            if look.cut:
                if self._cancelled:
                    return False
                continue  # there is more already
            if not status.startswith(b"DONE"):
                return False
            code = status.removeprefix(b"DONE").strip().decode("ascii", errors="replace")
            run.exit_code = int(code) if re.fullmatch(r"-?[0-9]{1,9}", code) else None
            if rest and not run.skipping:
                await self._take(rest.decode("utf-8", errors="replace"))  # a last line without a newline
            return True

    async def _take(self, line: str) -> None:
        line = line.strip()
        if not line:
            return
        try:
            event = parse_json(line)
        except ValueError:
            return
        if not isinstance(event, dict):
            return
        event = cast(dict[str, Any], event)
        kind = str(event.get("type") or "")[:80]
        run = self._run
        run.events += 1
        if run.events > MAX_EVENTS_PER_RUN:  # the event file is in the sandbox: anything there can write to it
            run.over_limit = True
            return
        run.seen.add(kind)
        if self._starts(kind, event) and not run.login_removed:
            await self._remove_login_file()
        mapped_events = self._read(kind, event)
        if run.iterations > self._limits.max_iterations:
            run.over_limit = True
        now = datetime.now(UTC)
        for mapped in mapped_events:
            self._queue.put_nowait(
                AgentEvent(
                    at=now,
                    kind=mapped.kind,
                    summary=self._scrub.text(mapped.summary),
                    data=cast(dict[str, Any], self._scrub.value(mapped.data)),
                    raw={
                        "_class": f"{self.label.split()[0].lower()}.{kind}",
                        **cast(dict[str, Any], self._scrub.value(event)),
                    },
                )
            )

    def _starts(self, kind: str, event: Mapping[str, Any]) -> bool:
        """Whether this event shows the CLI is running, its login read."""
        return kind in ("thread.started", "turn.started")

    def _read(self, kind: str, event: Mapping[str, Any]) -> list[Mapped]:
        """Notes what one event says about the run, and returns what to show of it."""
        run = self._run
        item = event.get("item")
        item = cast(dict[str, Any], item) if isinstance(item, dict) else {}
        if kind == "item.completed" and item.get("type") == "agent_message" and str(item.get("text") or "").strip():
            run.last_message = str(item["text"]).strip()
        if kind == "item.completed" and is_step(item):
            run.iterations += 1
        if kind == "turn.completed":
            run.turn_completed = True
            usage = event.get("usage")
            if isinstance(usage, dict):
                usage = cast(dict[str, Any], usage)
                run.prompt_tokens += as_count(usage.get("input_tokens")) or 0
                run.completion_tokens += as_count(usage.get("output_tokens")) or 0
        if kind in ("turn.failed", "error"):
            error = event.get("error")
            message = cast(dict[str, Any], error).get("message") if isinstance(error, dict) else event.get("message")
            run.failure = self._scrub.text(str(message or "Codex stopped with an error."))
        return map_codex_event(event)

    async def _remove_login_file(self) -> None:
        names = " ".join(shlex.quote(f"{self._home}/{rel}") for rel in self._login.files)
        removed, _ = await self._sh(f"rm -f {names} && ! ls {names} >/dev/null 2>&1")
        self._run.login_removed = removed
        if not removed:
            log.warning("native_login_not_removed_early")

    async def _leak_check(self) -> bool:
        """Whether the repository holds part of the login (the agent wrote it into a file): nothing is delivered.

        Every file that a change can hold: what git follows, wherever it is (an ignored folder too, once a file in it
        was added), and what it would add. A search that did not work is not a search that found nothing."""
        fragments = self._scrub.fragments
        if not fragments:
            return False
        path = f"{self._home}/leak-fragments"
        await self._ws.upload(("\n".join(fragments) + "\n").encode(), path)
        for which in ("", "--untracked "):  # what git follows, ignored or not; and what it does not yet
            found = await read_exactly(
                self._ws,
                f"GIT_CONFIG_GLOBAL=/dev/null git grep -l -a -F --no-color {which}-f {shlex.quote(path)} -- .",
                max_bytes=100_000,
                cwd=self._ws.workdir,
                timeout_s=300,
            )
            if found.exit_code == 0:
                log.error("native_login_in_repository", files=len(found.data.splitlines()))
                return True
            if found.exit_code != 1:
                log.error("native_leak_check_failed", exit_code=found.exit_code)
                raise AgentError(
                    "native_leak_check_failed",
                    "Could not check the change for the CLI login, so nothing is delivered from this run.",
                )
        return False

    async def _stop_processes(self) -> None:
        run = self._run
        if not run.pid:
            return
        # Only its own: a group keeps its number for as long as somebody is in it, but once all of it has ended the
        # number is free, and on a user's own computer (host mode) the next program to get it is theirs.
        # ``kill -TERM -- -5`` is an error in dash, the sandbox's shell: it takes a group only after ``-s``.
        group = f"-- -{run.pid} 2>/dev/null"
        ours = (
            f"began={shlex.quote(run.began)}; "
            f'ours() {{ now="$({_STARTED_AT} -p {run.pid} 2>/dev/null)"; '
            '[ -z "$began" ] || [ -z "$now" ] || [ "$(echo $now)" = "$(echo $began)" ]; }'
        )
        with contextlib.suppress(Exception):
            await self._sh(
                f"{ours}; ours && kill -s TERM {group} && sleep 1 && ours && kill -s KILL {group}; true",
                timeout_s=30,
            )

    async def _cleanup(self) -> bool:
        """Stops the CLI and removes its folder (login, config, logs, events). True when it is gone."""
        async with self._cleanup_lock:
            if self._cleaned:
                return True
            await self._stop_processes()
            home = shlex.quote(self._home)
            for wait_s in (0.5, 1.0, 0):  # a file written while it is removed, or a break in the connection
                try:
                    self._cleaned, _ = await self._sh(f"rm -rf {home} && test ! -e {home}", timeout_s=60)
                except Exception as error:
                    log.error("native_login_cleanup_failed", error=type(error).__name__)
                if self._cleaned or not wait_s:
                    break
                await asyncio.sleep(wait_s)
            if not self._cleaned:
                log.error("native_login_cleanup_failed")
            return self._cleaned

    def _outcome(self, leaked: bool) -> AgentOutcome:
        run = self._run
        metrics: dict[str, Any] = {
            "model": self._model,
            "iterations": run.iterations,
            "prompt_tokens": run.prompt_tokens or None,
            "completion_tokens": run.completion_tokens or None,
            "cost_usd": None,  # the plan pays; Codex reports no price
        }
        summary = self._scrub.text(run.last_message) if run.last_message else None
        if leaked:
            error = ErrorInfo(
                code="native_login_leaked",
                message="The agent wrote part of the CLI login into the repository. Nothing is delivered from this "
                "run.",
            )
            return AgentOutcome(kind=OutcomeKind.error, summary=None, error=error, **metrics)
        if self._cancelled and not run.turn_completed:
            return AgentOutcome(kind=OutcomeKind.cancelled, summary=summary, error=None, **metrics)
        if run.over_limit:
            error = ErrorInfo(code="max_iterations", message="Stopped: the step limit for this task was reached.")
            return AgentOutcome(kind=OutcomeKind.max_iterations, summary=summary, error=error, **metrics)
        if run.failure is not None:
            return AgentOutcome(kind=OutcomeKind.error, summary=summary, error=self._error(run.failure), **metrics)
        if run.turn_completed and run.exit_code == 0:
            return AgentOutcome(kind=OutcomeKind.finished, summary=summary, error=None, **metrics)
        detail = f"{self.label} exited without finishing its turn."
        if not self._started():
            detail = f"{self.label} did not start (is it installed in the sandbox image?)."
        return AgentOutcome(
            kind=OutcomeKind.error,
            summary=summary,
            error=ErrorInfo(code="native_cli_failed", message=detail),
            **metrics,
        )

    def _started(self) -> bool:
        return "thread.started" in self._run.seen

    def _error(self, message: str) -> ErrorInfo:
        return _error_for(message)

    async def _iter_events(self) -> AsyncIterator[AgentEvent]:
        while True:
            event = await self._queue.get()
            if event is None:
                return
            yield event
