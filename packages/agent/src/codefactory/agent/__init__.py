"""Code Factory agent adapter: the only package that talks to the OpenHands SDK (D-2).

Import the engine from ``codefactory.agent.openhands_engine`` (it loads the SDK); everything here is SDK-free.
"""

from codefactory.agent.exact import ExactOutput, read_exactly
from codefactory.agent.prompt import ANSWER_WRAP_UP, CHANGE_WRAP_UP, KEPT, PROGRAMS, TOOLS, render_task_prompt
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
    "ANSWER_WRAP_UP",
    "CHANGE_WRAP_UP",
    "KEPT",
    "PROGRAMS",
    "TOOLS",
    "AgentEngine",
    "AgentEvent",
    "AgentOutcome",
    "AgentSession",
    "AgentWorkspace",
    "CommandResult",
    "ExactOutput",
    "ModelEndpoint",
    "OpenedAgent",
    "OutcomeKind",
    "read_exactly",
    "render_task_prompt",
]
