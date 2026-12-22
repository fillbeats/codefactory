"""A scripted stand-in for `opencode acp`, shaped like OpenCode 2.5's real messages (configOptions for model and
mode, set_config_option, tool calls it runs without asking, free-limit errors). Standard library only.

A prompt's reply echoes the prompt text. A prompt containing USE_TOOL makes the agent start a tool call of its own
first (as OpenCode does when it is not locked down) and then wait for session/cancel; FREE_LIMIT answers with
OpenCode's free-usage-limit error. Every session/new, set_config_option and the OPENCODE_ environment are logged to
FAKE_ACP_LOG.
"""

import json
import os
import sys
from typing import Any

LOG = os.environ.get("FAKE_ACP_LOG")
MODELS = ["opencode/big-pickle", "opencode/deepseek-v4.1-flash-free", "opencode/nemotron-3.5-super-vl-free"]
config: dict[str, Any] = json.loads(os.environ.get("OPENCODE_CONFIG_CONTENT") or "{}")
agents = ["build", "plan", *config.get("agents", {})]
state: dict[str, dict[str, str]] = {}


def send(message: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def log(entry: dict[str, Any]) -> None:
    if LOG:
        with open(LOG, "a") as fh:
            fh.write(json.dumps(entry) + "\n")


def options(sid: str) -> list[dict[str, Any]]:
    return [
        {
            "id": "model",
            "category": "model",
            "type": "select",
            "currentValue": state[sid]["model"],
            "options": [{"value": m, "name": m} for m in MODELS],
        },
        {
            "id": "mode",
            "category": "mode",
            "type": "select",
            "currentValue": state[sid]["mode"],
            "options": [{"value": a, "name": a} for a in agents],
        },
    ]


def update(sid: str, body: dict[str, Any]) -> None:
    send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": body}})


log({"env": {k: v for k, v in os.environ.items() if k.startswith(("OPENCODE_", "CLAUDE", "CF_"))}})
for line in sys.stdin:
    msg = json.loads(line)
    method, params, rid = msg.get("method"), msg.get("params", {}), msg.get("id")
    if method == "initialize":
        send(
            {
                "jsonrpc": "2.0",
                "id": rid,
                "result": {"protocolVersion": 1, "agentInfo": {"name": "OpenCode", "version": "2.5.1"}},
            }
        )
    elif method == "session/new":
        log({"session_new": params})
        sid = f"ses_{len(state) + 1}"
        state[sid] = {"model": MODELS[2], "mode": config.get("default_agent", "build")}
        send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": sid, "configOptions": options(sid)}})
    elif method == "session/set_config_option":
        log({"set": params})
        state[params["sessionId"]][params["configId"]] = params["value"]
        send({"jsonrpc": "2.0", "id": rid, "result": {"configOptions": options(params["sessionId"])}})
    elif method == "session/prompt":
        sid = params["sessionId"]
        text = params["prompt"][0]["text"]
        if "FREE_LIMIT" in text:
            send(
                {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "error": {
                        "code": -32603,
                        "message": "Internal error: Free usage limit reached.",
                        "data": {"errorName": "provider.free-limit", "status": 429, "retryAfterMs": 4003000},
                    },
                }
            )
            continue
        if "USE_TOOL" in text:
            update(
                sid,
                {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "call-1",
                    "name": "read",
                    "title": "read",
                    "kind": "read",
                    "status": "pending",
                    "rawInput": {},
                },
            )
            cancel = json.loads(sys.stdin.readline())
            log({"cancel": cancel.get("method")})
            send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "cancelled", "usage": {}}})
            continue
        update(sid, {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "thinking..."}})
        update(sid, {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f"echo:{text}"}})
        update(
            sid, {"sessionUpdate": "usage_update", "used": 10, "size": 100, "cost": {"amount": 0, "currency": "USD"}}
        )
        send(
            {
                "jsonrpc": "2.0",
                "id": rid,
                "result": {"stopReason": "end_turn", "usage": {"inputTokens": 7, "outputTokens": 3}},
            }
        )
    elif method == "session/close":
        state.pop(params["sessionId"], None)
        send({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif rid is not None:
        send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "unknown"}})
