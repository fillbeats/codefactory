"""Claude Code as the whole agent (D-104): ``claude -p``, the unmodified program, inside the task's sandbox.

No credential of the user's goes in. Claude Code gets a pass for this task as its API key or subscription token, and the
address of the pass-through on the user's computer that holds the real one (``codefactory.modelproxy.claude``). What
runs, stops, limits and cleans up the program is ``NativeCodexSession``'s.
"""

from __future__ import annotations

import shlex
from collections.abc import Mapping
from typing import Any, cast

from codefactory.agent.mapping import Mapped, output_tail, short_line
from codefactory.agent.native import NativeCodexSession, StagedLogin
from codefactory.agent.types import as_count
from codefactory.contracts import ErrorInfo, TaskEventKind
from codefactory.core import redact_text

CLAUDE_NOTE = """\
You are running as Claude Code with your own tools, inside Code Factory's sandbox. Where these instructions say:
- "the file editor": use your own file tools or the shell;
- "view each screenshot with the file editor": open the .jpg with your Read tool;
- "call the finish tool": end your turn with your final message, starting it with `QUESTION:` or `INCOMPLETE:` when
  those apply.
Your shell and the commands these instructions name (cf-...) are available; use them. Do not look for, print or copy
any credentials: there are none for you to use."""

# Web tools: one runs on Anthropic's side (refused by the pass-through), the other has no internet to fetch from.
_NOT_AVAILABLE = ("WebSearch", "WebFetch")
_EDITS = ("Edit", "MultiEdit", "Write", "NotebookEdit")
_NOT_STEPS = ("TodoWrite",)


def claude_login(*, base_url: str, pass_token: str, auth: str, model: str) -> StagedLogin:
    """The environment Claude Code starts with, as a file it is read from and that is deleted once it runs."""
    env = {
        "ANTHROPIC_BASE_URL": base_url,
        "CLAUDE_CODE_OAUTH_TOKEN" if auth == "subscription" else "ANTHROPIC_API_KEY": pass_token,
        # Its own side calls (titles, helpers) use the task's model too: the pass is good for no other.
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": model,
        "ANTHROPIC_DEFAULT_SONNET_MODEL": model,
        "ANTHROPIC_DEFAULT_OPUS_MODEL": model,
        "CLAUDE_CODE_SUBAGENT_MODEL": model,
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "DISABLE_AUTOUPDATER": "1",
    }
    lines = "".join(f"export {name}={shlex.quote(value)}\n" for name, value in env.items())
    return StagedLogin(files={"env": lines.encode()}, secrets=(pass_token,))


def _line(text: str) -> str:
    return " ".join(redact_text(text).split())


def _blocks(event: Mapping[str, Any]) -> list[dict[str, Any]]:
    message = event.get("message")
    content = cast(dict[str, Any], message).get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return []
    return [cast(dict[str, Any], block) for block in cast(list[Any], content) if isinstance(block, dict)]


def _text_of(content: object) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = [cast(dict[str, Any], p) for p in cast(list[Any], content) if isinstance(p, dict)]
    return "\n".join(str(p.get("text") or "") for p in parts if p.get("type") == "text")


def _tool_use(block: Mapping[str, Any]) -> Mapped:
    name = str(block.get("name") or "a tool")
    given = block.get("input")
    given = cast(dict[str, Any], given) if isinstance(given, dict) else {}
    ref = {"item_id": block.get("id")}
    if name == "Bash":
        command = str(given.get("command") or "")
        return Mapped(
            TaskEventKind.command, _line(command) or "(empty command)", {**ref, "command": redact_text(command)}
        )
    if name in _EDITS:
        path = str(given.get("file_path") or given.get("notebook_path") or "")
        op = "created" if name == "Write" else "edited"
        return Mapped(TaskEventKind.file_edit, _line(f"{op} {path}"), {**ref, "path": path, "op": op})
    todos = given.get("todos")
    if name == "TodoWrite" and isinstance(todos, list):
        todos = cast(list[Any], todos)
        done = sum(1 for t in todos if isinstance(t, dict) and cast(dict[str, Any], t).get("status") == "completed")
        return Mapped(TaskEventKind.plan, f"{done} of {len(todos)} steps done", {"done": done, "total": len(todos)})
    return Mapped(TaskEventKind.other, _line(f"used {name}"), ref)


class NativeClaudeSession(NativeCodexSession):
    """``AgentSession`` for Claude Code in the sandbox, read from its ``stream-json`` events."""

    label = "Claude Code"

    def __init__(self, *args: Any, claude: str = "claude", **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._claude = claude
        self._commands: set[str] = set()  # ids of shell commands, whose results are shown

    def _note(self) -> str:
        return CLAUDE_NOTE

    def _config_files(self) -> dict[str, bytes]:
        return {}

    def _command(self, home: str) -> str:
        args = [
            shlex.quote(self._claude), "-p", "--output-format", "stream-json", "--verbose",
            "--dangerously-skip-permissions",  # the sandbox is the boundary
            "--no-session-persistence",
            "--setting-sources", "user",  # nothing the repository ships decides how the agent runs
            "--strict-mcp-config",
            "--disallowedTools", ",".join(_NOT_AVAILABLE),
            "--model", shlex.quote(self._model),
        ]  # fmt: skip
        if self._effort and self._effort != "minimal":
            args += ["--effort", shlex.quote(self._effort)]
        # The file is gone before Claude Code starts. ``exec``: the variables are for it, not for the script around it.
        return f"( . {home}/env && rm -f {home}/env && CLAUDE_CONFIG_DIR={home} exec {' '.join(args)} )"

    def _starts(self, kind: str, event: Mapping[str, Any]) -> bool:
        return kind == "system" and event.get("subtype") == "init"

    def _started(self) -> bool:
        return "system" in self._run.seen

    def _read(self, kind: str, event: Mapping[str, Any]) -> list[Mapped]:
        run = self._run
        shown: list[Mapped] = []
        own = not event.get("parent_tool_use_id")  # a helper's words are not the agent's answer
        if kind == "assistant":
            for block in _blocks(event):
                if block.get("type") == "text" and str(block.get("text") or "").strip():
                    if own:
                        run.last_message = str(block["text"]).strip()
                    shown.append(Mapped(TaskEventKind.agent_message, _line(str(block["text"]))))
                elif block.get("type") == "tool_use":
                    name = str(block.get("name") or "")
                    if name == "Bash":
                        self._commands.add(str(block.get("id")))
                    if name not in _NOT_STEPS:
                        run.iterations += 1
                    shown.append(_tool_use(block))
        elif kind == "user":
            for block in _blocks(event):
                if block.get("type") != "tool_result" or str(block.get("tool_use_id")) not in self._commands:
                    continue
                output = _text_of(block.get("content"))
                failed = bool(block.get("is_error"))
                last = next((short_line(ln.strip()) for ln in reversed(output.splitlines()) if ln.strip()), "")
                summary = "failed" if failed else "finished"
                shown.append(
                    Mapped(
                        TaskEventKind.command_output,
                        _line(f"{summary} · {last}" if last else summary),
                        {"item_id": block.get("tool_use_id"), "timed_out": False, "output_tail": output_tail(output)},
                    )
                )
        elif kind == "result":
            usage = event.get("usage")
            if isinstance(usage, dict):
                usage = cast(dict[str, Any], usage)
                run.prompt_tokens += sum(
                    as_count(usage.get(name)) or 0
                    for name in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
                )
                run.completion_tokens += as_count(usage.get("output_tokens")) or 0
            if event.get("subtype") == "success" and not event.get("is_error"):
                run.turn_completed = True
                text = str(event.get("result") or "").strip()
                if text:
                    run.last_message = text
            else:
                message = str(event.get("result") or event.get("subtype") or "Claude Code stopped with an error.")
                run.failure = self._scrub.text(message)
                shown.append(Mapped(TaskEventKind.error, _line(run.failure), {"source": "claude"}))
        return shown

    def _error(self, message: str) -> ErrorInfo:
        low = message.lower()
        if "budget" in low and "used up" in low:
            return ErrorInfo(code="max_budget", message="Stopped: the task's model budget is used up.")
        if "401" in low or "authentication" in low or "invalid api key" in low or "/login" in low:
            return ErrorInfo(
                code="native_login_failed",
                message="Anthropic did not accept the Claude login or API key of the computer that ran this. Check it "
                "there and start codefactory up again.",
            )
        if "limit" in low or "quota" in low or "429" in low or "credit" in low:
            return ErrorInfo(code="model_quota", message=f"Claude hit a usage limit: {message[:300]}")
        return ErrorInfo(code="native_cli_failed", message=f"Claude Code stopped: {message[:400]}")


__all__ = ["CLAUDE_NOTE", "NativeClaudeSession", "claude_login"]
