#!/usr/bin/env python3
"""A scripted stand-in for ``claude -p --output-format stream-json`` (FAKE_CLAUDE_SCENARIO picks what it does). It
records what it saw in FAKE_CLAUDE_LOG: its arguments, the prompt, its variables, and whether the pass file remained."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

home = Path(os.environ["CLAUDE_CONFIG_DIR"])
scenario = os.environ.get("FAKE_CLAUDE_SCENARIO", "ok")
record: dict[str, object] = {
    "argv": sys.argv[1:],
    "prompt": sys.stdin.read(),
    "env": {k: v for k, v in os.environ.items() if k.startswith(("ANTHROPIC_", "CLAUDE_CODE_OAUTH"))},
    "pass_file_left": (home / "env").exists(),
}
Path(os.environ["FAKE_CLAUDE_LOG"]).write_text(json.dumps(record))


def emit(event: dict[str, object]) -> None:
    print(json.dumps(event), flush=True)


def use(n: str, name: str, **given: object) -> None:
    block = {"type": "tool_use", "id": n, "name": name, "input": given}
    emit({"type": "assistant", "message": {"content": [block]}})


def result(text: str, *, ok: bool) -> None:
    usage = {"input_tokens": 200, "cache_read_input_tokens": 1000, "output_tokens": 80}
    emit(
        {"type": "result", "subtype": "success" if ok else "error_during_execution", "is_error": not ok,
         "result": text, "usage": usage}
    )  # fmt: skip


emit({"type": "system", "subtype": "init"})
if scenario == "budget":
    result("API Error: 402 The task's model budget is used up.", ok=False)
    sys.exit(1)
if scenario == "bad_key":
    result("API Error: 401 invalid x-api-key", ok=False)
    sys.exit(1)
if scenario == "limit":
    result("Claude AI usage limit reached", ok=False)
    sys.exit(1)
if scenario == "loop":
    for i in range(50):
        use(f"t{i}", "Bash", command="true")
use("t1", "Bash", command="echo hello")
emit({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "hello\n"}]}})
use("t2", "Write", file_path="hello.txt", content="hello")
emit({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t2", "content": "ok"}]}})
emit({"type": "assistant", "message": {"content": [{"type": "text", "text": "Created hello.txt."}]}})
result("Created hello.txt.", ok=True)
