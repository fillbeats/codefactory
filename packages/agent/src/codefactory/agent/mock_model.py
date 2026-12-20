"""Scripted OpenAI-compatible chat completions server, for tests and for trying the pipeline without Vizhi.

Not a model: it replays fixed scripts. Used by the docker tests and the ``mock`` profile (``profiles/mock.yaml``).

Stateless: the step is derived from how many assistant turns are already in the request, so every
conversation replays the same script. The script is chosen by the X-Mock-Script header, or by a
``task-<script>`` entry in X-Vizhi-Tags (so the real engine, which sets the tags, can pick it through the
task id).

Scripts:
  basic    explore -> write a file -> finish
  slow     run `sleep 60` (used to test pause/cancel)
  loop     never finish (used to test max iterations, budget and the condenser)
  reply    explore -> answer in a plain message, without the finish tool (some models do this)
  wrapup   keep exploring until told the step limit is reached, then finish with an answer
"""

from __future__ import annotations

import json
import sys
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

REQUESTS: list[dict[str, object]] = []
SCRIPTS = ("basic", "slow", "loop", "reply", "wrapup")


def _script_from_tags(tags: str) -> str:
    for tag in tags.split(","):
        name = tag.strip().removeprefix("task-")
        if name in SCRIPTS:
            return name
    return "basic"


def start(port: int = 0) -> tuple[ThreadingHTTPServer, int]:
    """Serve in a daemon thread; returns the server and its port.

    Docker Desktop (macOS) forwards host.docker.internal to the host's loopback, so 127.0.0.1 is enough there. On
    Linux, host-gateway is the bridge address, so the server must listen on all interfaces (CI only).
    """
    import threading

    host = "0.0.0.0" if sys.platform == "linux" else "127.0.0.1"  # noqa: S104
    server = ThreadingHTTPServer((host, port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, server.server_address[1]


def tool_name(tools: list[dict[str, Any]], needle: str) -> str:
    for t in tools:
        name = t.get("function", {}).get("name", "")
        if needle in name:
            return name
    raise KeyError(f"no tool containing {needle!r}; got {[t.get('function', {}).get('name') for t in tools]}")


def call(name: str, args: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": f"call_{uuid.uuid4().hex[:12]}",
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }


def _told_to_wrap_up(msgs: list[dict[str, Any]]) -> bool:
    return any(m.get("role") == "user" and "step limit" in json.dumps(m.get("content")) for m in msgs)


def plan(
    script: str, step: int, tools: list[dict[str, Any]], msgs: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    term = tool_name(tools, "terminal")
    finish = tool_name(tools, "finish")
    if script == "basic":
        steps = [
            ("Let me look at the repository.", [call(term, {"command": "ls -la && cat README.md"})]),
            (
                "I'll add the file.",
                [call(term, {"command": "printf 'hello from the agent\\n' > HELLO.md && git status --short"})],
            ),
            (None, [call(finish, {"message": "Added HELLO.md with a greeting. Verified with git status."})]),
        ]
    elif script == "slow":
        steps = [("Running a long command.", [call(term, {"command": "sleep 60", "timeout": 120})])] * 50
    elif script == "loop":
        steps = [(f"Step {step}: still working.", [call(term, {"command": f"echo step {step}"})])] * 1000
    elif script == "reply":
        if step == 0:
            return {"role": "assistant", "content": "Looking.", "tool_calls": [call(term, {"command": "ls -la"})]}
        return {"role": "assistant", "content": "## Summary\nA tiny repository with a README."}
    elif script == "wrapup":
        if _told_to_wrap_up(msgs or []):
            return {
                "role": "assistant",
                "content": None,
                "tool_calls": [call(finish, {"message": "Wrapped-up answer."})],
            }
        steps = [(f"Exploring {step}.", [call(term, {"command": f"echo explore {step}"})])] * 1000
    else:
        raise ValueError(script)
    text, calls = steps[min(step, len(steps) - 1)]
    return {"role": "assistant", "content": text, "tool_calls": calls}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        pass

    def do_GET(self) -> None:
        self._json(200, {"object": "list", "data": [{"id": "mock-coder", "object": "model"}]})

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))))
        script = self.headers.get("x-mock-script") or _script_from_tags(self.headers.get("x-vizhi-tags", ""))
        tools = body.get("tools") or []
        msgs = body.get("messages", [])
        step = sum(1 for m in msgs if m.get("role") == "assistant")
        REQUESTS.append(
            {
                "t": time.time(),
                "path": self.path,
                "script": script,
                "step": step,
                "stream": body.get("stream"),
                "model": body.get("model"),
                "tool_names": [t.get("function", {}).get("name") for t in tools],
                "tool_choice": body.get("tool_choice"),
                "n_messages": len(msgs),
                "headers": {k.lower(): v for k, v in self.headers.items() if k.lower().startswith("x-")},
            }
        )
        # Calls without tools (condenser, titles) get plain text.
        msg = (
            plan(script, step, tools, msgs) if tools else {"role": "assistant", "content": "Summary of earlier steps."}
        )
        usage = {"prompt_tokens": 1000, "completion_tokens": 100, "total_tokens": 1100}
        if body.get("stream"):
            self._stream(msg, usage)
        else:
            self._json(
                200,
                {
                    "id": f"chatcmpl-{uuid.uuid4().hex[:8]}",
                    "object": "chat.completion",
                    "created": int(time.time()),
                    "model": body.get("model", "mock-coder"),
                    "choices": [
                        {"index": 0, "message": msg, "finish_reason": "tool_calls" if msg.get("tool_calls") else "stop"}
                    ],
                    "usage": usage,
                },
            )

    def _json(self, code: int, obj: dict[str, Any]) -> None:
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _stream(self, msg: dict[str, Any], usage: dict[str, Any]) -> None:
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        cid = f"chatcmpl-{uuid.uuid4().hex[:8]}"

        def chunk(delta: dict[str, Any], finish: str | None = None, with_usage: bool = False) -> None:
            obj: dict[str, Any] = {
                "id": cid,
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": "mock-coder",
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            }
            if with_usage:
                obj["usage"] = usage
            self.wfile.write(f"data: {json.dumps(obj)}\n\n".encode())

        chunk({"role": "assistant", "content": msg.get("content") or ""})
        for i, c in enumerate(msg.get("tool_calls") or []):
            args = c["function"]["arguments"]
            chunk(
                {
                    "tool_calls": [
                        {
                            "index": i,
                            "id": c["id"],
                            "type": "function",
                            "function": {"name": c["function"]["name"], "arguments": ""},
                        }
                    ]
                }
            )
            for j in range(0, len(args), 16):
                chunk({"tool_calls": [{"index": i, "function": {"arguments": args[j : j + 16]}}]})
        chunk({}, "tool_calls" if msg.get("tool_calls") else "stop", with_usage=True)
        self.wfile.write(b"data: [DONE]\n\n")


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 18999
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
