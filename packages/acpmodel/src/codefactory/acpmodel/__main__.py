"""``python -m codefactory.acpmodel``: serve chat completions answered by an ACP agent.

    CF_ACP_BRIDGE_KEY=<any local secret> uv run python -m codefactory.acpmodel \\
        --agent "npx -y @agentclientprotocol/claude-agent-acp@0.119.0" --port 8791

Then point a profile at it (``profiles/claude-acp.yaml``): ``CF_ACP_BRIDGE_URL=http://host.docker.internal:8791``.

With OpenCode as the agent (``--agent "opencode acp"``, profile ``opencode-acp``, its own port such as 8792), the
agent is started locked down; see ``client.py``.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import shlex
import sys
from pathlib import Path

import uvicorn

from codefactory.acpmodel.app import create_app
from codefactory.acpmodel.bridge import COMPACT_AT_TOKENS, PROMPT_TIMEOUT_S, Bridge
from codefactory.acpmodel.client import AcpClient
from codefactory.acpmodel.protocol import CALL_FORMATS, default_call_format
from codefactory.core import Settings, configure_logging
from codefactory.core.servers import limited_http

DEFAULT_AGENT = "npx -y @agentclientprotocol/claude-agent-acp@0.119.0"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m codefactory.acpmodel", description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--agent", default=os.environ.get("CF_ACP_AGENT", DEFAULT_AGENT), help="ACP agent command")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8791)
    parser.add_argument("--key-env", default="CF_ACP_BRIDGE_KEY", help="environment variable holding the bearer key")
    parser.add_argument("--max-sessions", type=int, default=32)
    parser.add_argument("--timeout", type=float, default=PROMPT_TIMEOUT_S, help="seconds per model reply")
    parser.add_argument(
        "--compact-at",
        type=int,
        default=COMPACT_AT_TOKENS,
        help="compact a Claude session past this many tokens (0: never)",
    )
    parser.add_argument(
        "--call-format",
        choices=CALL_FORMATS,
        default=os.environ.get("CF_ACP_CALL_FORMAT") or None,
        help="how the model is asked to write tool calls (default: invoke for Claude, json for other agents)",
    )
    parser.add_argument("--transcripts", type=Path, default=None, help="write prompts and replies per task (debug)")
    args = parser.parse_args(argv)

    key = os.environ.get(args.key_env, "")
    if not key:
        sys.stderr.write(f"{args.key_env} is not set: the bridge needs a bearer key.\n")
        return 2
    configure_logging(Settings())
    client = AcpClient(shlex.split(args.agent))
    bridge = Bridge(
        client,
        max_sessions=args.max_sessions,
        prompt_timeout_s=args.timeout,
        transcripts=args.transcripts,
        compact_at_tokens=args.compact_at,
        call_format=args.call_format or default_call_format(client.kind),
    )
    app = create_app(bridge, api_key=key)

    async def serve() -> None:
        await client.start()
        server = uvicorn.Server(
            uvicorn.Config(
                app, host=args.host, port=args.port, http=limited_http(), log_config=None, log_level="warning"
            )
        )
        try:
            await server.serve()
        finally:
            await client.aclose()

    sys.stderr.write(f"ACP model bridge on http://{args.host}:{args.port}/v1 (agent: {args.agent}, {client.kind})\n")
    asyncio.run(serve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
