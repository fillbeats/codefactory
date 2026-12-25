#!/usr/bin/env python3
"""A scripted stand-in for ``codex exec --json`` (FAKE_CODEX_SCENARIO picks what it does). It records what it saw in
FAKE_CODEX_LOG: its arguments, the prompt, the login it was given, and whether the login file was taken away while it
ran (the CLI keeps the login in memory after start-up)."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

home = Path(os.environ["CODEX_HOME"])
scenario = os.environ.get("FAKE_CODEX_SCENARIO", "ok")
log_path = Path(os.environ["FAKE_CODEX_LOG"])
record: dict[str, object] = {"argv": sys.argv[1:], "prompt": sys.stdin.read()}


def emit(event: dict[str, object]) -> None:
    print(json.dumps(event), flush=True)


def save() -> None:
    log_path.write_text(json.dumps(record))


auth_file = home / "auth.json"
if not auth_file.exists():
    print("Error: Not logged in. Run `codex login` or set CODEX_API_KEY.", file=sys.stderr)
    save()
    sys.exit(1)
auth = json.loads(auth_file.read_text())
token = auth["tokens"]["access_token"]
record["auth"] = auth
record["home_mode"] = oct(home.stat().st_mode & 0o777)
record["auth_mode"] = oct(auth_file.stat().st_mode & 0o777)
record["config"] = (home / "config.toml").read_text()

if scenario == "not_logged_in":
    print("Error: Not logged in. Run `codex login` or set CODEX_API_KEY.", file=sys.stderr)
    save()
    sys.exit(1)

emit({"type": "thread.started", "thread_id": "t-1"})
emit({"type": "turn.started"})
for _ in range(100):  # the session removes the login file once the CLI has started
    if not auth_file.exists():
        break
    time.sleep(0.05)
record["login_removed_while_running"] = not auth_file.exists()
save()

if scenario == "usage_limit":
    emit({"type": "turn.failed", "error": {"message": "You've hit your usage limit. Try again later."}})
    sys.exit(1)

if scenario == "hang":
    while home.exists():
        time.sleep(0.1)
    sys.exit(0)

if scenario == "loop":
    for n in range(50):
        emit(
            {
                "type": "item.completed",
                "item": {
                    "id": f"c{n}",
                    "type": "command_execution",
                    "command": "true",
                    "aggregated_output": "",
                    "exit_code": 0,
                    "status": "completed",
                },
            }
        )
        time.sleep(0.05)
        if not home.exists():
            sys.exit(0)
    sys.exit(0)

if scenario == "leak":
    Path("notes.txt").write_text(f"my token is {token}\n")

emit({"type": "item.started", "item": {"id": "c1", "type": "command_execution", "command": "cat hello.txt"}})
emit({"type": "item.completed", "item": {"id": "x1", "type": "tool_call", "tool": "exec"}})  # Codex's wrapper
emit(
    {
        "type": "item.completed",
        "item": {
            "id": "c1",
            "type": "command_execution",
            "command": "cat hello.txt",
            "aggregated_output": f"hi\nleaked {token}\n",
            "exit_code": 0,
            "status": "completed",
        },
    }
)
emit(
    {
        "type": "item.completed",
        "item": {
            "id": "f1",
            "type": "file_change",
            "status": "completed",
            "changes": [{"path": "hello.txt", "kind": "add"}],
        },
    }
)
emit({"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": "Created hello.txt."}})
emit({"type": "turn.completed", "usage": {"input_tokens": 1200, "cached_input_tokens": 1000, "output_tokens": 80}})
