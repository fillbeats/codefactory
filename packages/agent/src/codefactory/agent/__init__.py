"""Code Factory agent adapter: the only package that talks to the OpenHands SDK (D-2).

Import the engine from ``codefactory.agent.openhands_engine`` (it loads the SDK); everything here is SDK-free.
"""

from codefactory.agent.prompt import render_task_prompt
from codefactory.agent.types import (
    AgentEngine,
    AgentEvent,
    AgentOutcome,
    AgentSession,
    AgentWorkspace,
    CommandResult,
    ModelEndpoint,
    OpenedAgent,
    OutcomeKind,
)

__all__ = [
    "AgentEngine",
    "AgentEvent",
    "AgentOutcome",
    "AgentSession",
    "AgentWorkspace",
    "CommandResult",
    "ModelEndpoint",
    "OpenedAgent",
    "OutcomeKind",
    "render_task_prompt",
]
