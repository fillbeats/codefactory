"""A scripted ACP agent on stdin/stdout, for AcpClient tests. Standard library only.

Each prompt's reply is the prompt text reversed in words, unless the prompt contains ``ASK_PERMISSION`` (the agent
asks the client for a permission first and reports the outcome) or ``CRASH`` (the process exits). It records every
``session/new`` params and its environment in the file named by FAKE_ACP_LOG.
"""

import json
import os
import sys
import time
from typing import Any

LOG = os.environ.get("FAKE_ACP_LOG")
sessions: dict[str, float] = {}
next_id = 1000


def send(message: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def log(entry: dict[str, Any]) -> None:
    if LOG:
        with open(LOG, "a") as fh:
            fh.write(json.dumps(entry) + "\n")


def update(session_id: str, body: dict[str, Any]) -> None:
    send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": session_id, "update": body}})


def read() -> dict[str, Any]:
    line = sys.stdin.readline()
    if not line:
        sys.exit(0)
    value: dict[str, Any] = json.loads(line)
    return value


log({"cwd": os.getcwd(), "files": os.listdir(".")})
log({"env": {k: v for k, v in os.environ.items() if k.startswith(("CLAUDE", "ANTHROPIC", "CF_", "ENABLE_"))}})
while True:
    msg = read()
    method: Any = msg.get("method")
    params: dict[str, Any] = msg.get("params", {})
    rid: Any = msg.get("id")
    if method == "initialize":
        send(
            {
                "jsonrpc": "2.0",
                "id": rid,
                "result": {"protocolVersion": 1, "agentInfo": {"name": "fake", "version": "1"}},
            }
        )
    elif method == "session/new":
        log({"session_new": params})
        sid = f"s{len(sessions) + 1}"
        sessions[sid] = 0.0
        send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": sid}})
    elif method == "session/prompt":
        sid: str = params["sessionId"]
        text: str = params["prompt"][0]["text"]
        if "CRASH" in text:
            sys.exit(3)
        if "ODD_LINES" in text:
            for line in ("[" * 300_000, '{"id": %s}' % ("9" * 5_000), "not json", "[]", '"text"', "null"):
                sys.stdout.write(line + "\n")
        if "THINK" in text:  # what a long think looks like: only the model's own stream says anything
            for _ in range(8):
                time.sleep(0.15)
                message = {"type": "stream_event", "event": {"type": "content_block_delta"}}
                raw = {"sessionId": sid, "message": message}
                send({"jsonrpc": "2.0", "method": "_claude/sdkMessage", "params": raw})
        if "REFUSE" in text:
            update(sid, {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "API Error: no."}})
            send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "refusal"}})
            continue
        if "HANG" in text:
            continue  # never answers this prompt (and streams nothing)
        if "ASK_PERMISSION" in text:
            next_id += 1
            send(
                {"jsonrpc": "2.0", "id": next_id, "method": "session/request_permission", "params": {"sessionId": sid}}
            )
            answer = read()
            reply = json.dumps(answer.get("result"))
        elif text.startswith("ECHO:"):
            reply = text[5:]  # the reply is the rest of the prompt, verbatim (newlines kept)
        else:
            reply = " ".join(reversed(text.split()))
        for i in range(0, len(reply), 7):
            update(sid, {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": reply[i : i + 7]}})
        sessions[sid] += 0.25
        update(
            sid,
            {
                "sessionUpdate": "usage_update",
                "used": 1,
                "size": 2,
                "cost": {"amount": sessions[sid]},
                "_meta": {"_claude/model": "fake-model"},
            },
        )
        usage = {"inputTokens": 3, "outputTokens": 5, "cachedReadTokens": 7, "cachedWriteTokens": 11}
        send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn", "usage": usage}})
    elif method == "session/cancel":
        log({"cancel": params})
    elif method == "session/close":
        sessions.pop(params["sessionId"], None)
        send({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif rid is not None:
        send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "unknown"}})
