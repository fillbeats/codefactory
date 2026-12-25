"""A scripted stand-in for codex-acp and `agy acp`, shaped like their real messages (codex-acp 2.18, Antigravity CLI
1.6: configOptions for model, reasoning effort and mode; a system prompt only in ``append`` mode; tool calls the agent
starts on its own). Standard library only. FAKE_KIND is ``codex`` or ``antigravity``.

A prompt's reply echoes the prompt text. A prompt containing USE_TOOL makes the agent start a tool call of its own
(Codex's apply_patch) and wait for session/cancel. Every session/new, set_config_option and the agent's CODEX_/
INITIAL_/NO_BROWSER environment and argv are logged to FAKE_ACP_LOG.
"""

import json
import os
import sys
from typing import Any

LOG = os.environ.get("FAKE_ACP_LOG")
KIND = os.environ.get("FAKE_KIND", "codex")
MODELS = ["gpt-6-luna", "gpt-5.6-luna"] if KIND == "codex" else ["gemini-helium", "gemini-4-hydrogen"]
EFFORT_ID = "reasoning_effort" if KIND == "codex" else "thought_level"
MODES = ["read-only", "workspace-write", "agent"] if KIND == "codex" else ["default", "accept-edits", "auto"]
state: dict[str, dict[str, str]] = {}


def send(message: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def log(entry: dict[str, Any]) -> None:
    if LOG:
        with open(LOG, "a") as fh:
            fh.write(json.dumps(entry) + "\n")


def select(option_id: str, category: str, current: str, values: list[str]) -> dict[str, Any]:
    return {
        "id": option_id,
        "category": category,
        "type": "select",
        "currentValue": current,
        "options": [{"value": v, "name": v} for v in values],
    }


def options(sid: str) -> list[dict[str, Any]]:
    s = state[sid]
    return [
        select("model", "model", s["model"], MODELS),
        select(EFFORT_ID, "thought_level", s[EFFORT_ID], ["low", "medium", "high"]),
        select("mode", "mode", s["mode"], MODES),
    ]


def update(sid: str, body: dict[str, Any]) -> None:
    send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": body}})


log(
    {
        "env": {k: v for k, v in os.environ.items() if k.startswith(("CODEX_", "INITIAL_", "NO_BROWSER", "CLAUDE"))},
        "argv": sys.argv[1:],
    }
)
for line in sys.stdin:
    msg = json.loads(line)
    method, params, rid = msg.get("method"), msg.get("params", {}), msg.get("id")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1, "agentInfo": {"name": KIND}}})
    elif method == "session/new":
        log({"session_new": params})
        system: dict[str, Any] = params.get("systemPrompt") or {}
        if system.get("mode") != "append":
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": "systemPrompt requires append"}})
            continue
        sid = f"{KIND}_{len(state) + 1}"
        state[sid] = {"model": MODELS[0], EFFORT_ID: "medium", "mode": "agent" if KIND == "codex" else "default"}
        send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": sid, "configOptions": options(sid)}})
    elif method == "session/set_config_option":
        log({"set": params})
        state[params["sessionId"]][params["configId"]] = params["value"]
        send({"jsonrpc": "2.0", "id": rid, "result": {"configOptions": options(params["sessionId"])}})
    elif method == "session/prompt":
        sid = params["sessionId"]
        text = params["prompt"][0]["text"]
        if "USE_TOOL" in text:
            update(sid, {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Editing."}})
            update(
                sid,
                {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "call-1",
                    "title": "apply_patch",
                    "kind": "edit",
                    "status": "pending",
                },
            )
            cancel = json.loads(sys.stdin.readline())
            log({"cancel": cancel.get("method")})
            send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "cancelled", "usage": {}}})
            continue
        update(sid, {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f"echo:{text}"}})
        update(sid, {"sessionUpdate": "usage_update", "used": 10, "size": 100})
        send(
            {
                "jsonrpc": "2.0",
                "id": rid,
                "result": {
                    "stopReason": "end_turn",
                    "usage": {"inputTokens": 5, "cachedReadTokens": 20, "outputTokens": 3, "thoughtTokens": 2},
                },
            }
        )
    elif method == "session/close":
        state.pop(params["sessionId"], None)
        send({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif rid is not None:
        send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "unknown"}})
