"""Model over ACP: an OpenAI-compatible chat completions endpoint answered by an Agent Client Protocol agent.

For running Code Factory without Vizhi: the coding agent calls this bridge like any model, and the bridge asks an
ACP agent (by default Claude through ``@agentclientprotocol/claude-agent-acp``, with none of its own tools) for each
reply, turning ``<tool_call>`` blocks in its text into native tool calls. ``AcpClient`` is the protocol client,
``Bridge`` the session-reusing completion logic, ``create_app`` the HTTP surface.
"""

from codefactory.acpmodel.app import create_app
from codefactory.acpmodel.bridge import Bridge, BridgeError, TaskStats, acp_model
from codefactory.acpmodel.client import AcpClient, AcpError, PromptOutcome
from codefactory.acpmodel.protocol import ParsedReply, parse_reply, system_prompt

__all__ = [
    "AcpClient",
    "AcpError",
    "Bridge",
    "BridgeError",
    "ParsedReply",
    "PromptOutcome",
    "TaskStats",
    "acp_model",
    "create_app",
    "parse_reply",
    "system_prompt",
]
