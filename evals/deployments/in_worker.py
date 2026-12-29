"""Runs inside the worker's container or pod (compose.py and k8s.py copy it there).

in_worker.py model              the scripted model, on 127.0.0.1:8899 of the worker's pod
in_worker.py task <script>      a new task for the deployed worker; prints its id
in_worker.py show <task id>     the task as JSON, with its last events
in_worker.py stop <task id>     its live app has expired
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
from datetime import UTC, datetime
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

from codefactory.agent import mock_model
from codefactory.contracts import LocalRepoSource, TaskSpec
from codefactory.core import new_id
from codefactory.store import PostgresTaskStore, async_database_url

PORT = 8899
PAGE = "<h1>Hello from the sandbox</h1>"
# What the "model" does, by the word in the prompt.
COMMANDS = {
    "live": [
        f"mkdir -p site && echo '{PAGE}' > site/index.html && ls -la",
        'cf-live 3000 --title "Hello" --cwd site -- python3 -m http.server 3000 --bind 127.0.0.1',
    ],
    # Several files: on Docker one alone cannot be over the limit.
    "disk": ["for i in 1 2 3 4; do head -c 1000M /dev/zero > /workspace/big$i; done; sleep 100"],
    # Memory that is really used: a page that is only asked for costs nothing.
    "memory": ["python3 -c 'b = b\"x\" * (3 << 30); print(len(b))'", "echo the sandbox is still there > alive.txt"],
    "slow": ["echo started > started.txt", "sleep 25", "echo ended > ended.txt"],
}


def plan(script: str, step: int, tools: list[dict[str, Any]], msgs: Any = None) -> dict[str, Any]:
    text = json.dumps(msgs or [])
    commands = next(steps for name, steps in COMMANDS.items() if f"SCRIPT={name}" in text)
    if step < len(commands):
        call = mock_model.call(mock_model.tool_name(tools, "terminal"), {"command": commands[step], "timeout": 120})
        return {"role": "assistant", "content": f"Step {step}.", "tool_calls": [call]}
    call = mock_model.call(mock_model.tool_name(tools, "finish"), {"message": "Done as asked."})
    return {"role": "assistant", "content": None, "tool_calls": [call]}


async def main() -> None:
    what, *args = sys.argv[1:]
    if what == "model":
        mock_model.plan = plan
        server = ThreadingHTTPServer(("127.0.0.1", PORT), mock_model.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        await asyncio.Event().wait()
    store = PostgresTaskStore.connect(async_database_url(os.environ["CF_DATABASE_URL"]))
    try:
        if what == "task":
            repo = Path("/data/runs/eval-repo")  # the shared volume: a worker that takes over must find it
            repo.mkdir(parents=True, exist_ok=True)  # noqa: ASYNC240 - a script with nothing else to do
            (repo / "README.md").write_text("# A small site\n")
            spec = TaskSpec(
                id=new_id(),
                prompt=f"Make a small site. SCRIPT={args[0]}",
                repo=LocalRepoSource(path=str(repo)),
                profile="mock",
                checks=["test -f README.md"],
            )
            await store.create_task(spec, owner="eval", title=f"eval {args[0]}")
            print(spec.id)
        elif what == "show":
            record = await store.get_task(args[0])
            assert record is not None  # noqa: S101
            events = await store.list_events(args[0])
            data = json.loads(record.model_dump_json())
            data["events"] = [json.loads(e.model_dump_json()) for e in events][-15:]
            print(json.dumps(data))
        elif what == "stop":
            record = await store.get_task(args[0])
            assert record is not None and record.live is not None  # noqa: S101
            await store.set_live(args[0], record.live.model_copy(update={"expires_at": datetime.now(UTC)}))
    finally:
        await store.close()


asyncio.run(main())
