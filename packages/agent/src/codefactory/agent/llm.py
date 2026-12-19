"""Build the OpenHands model client and agent from a Code Factory profile."""

from __future__ import annotations

from openhands.sdk import LLM, Agent, Tool
from openhands.tools.file_editor import FileEditorTool
from openhands.tools.preset.default import get_default_condenser, register_default_tools
from openhands.tools.task_tracker import TaskTrackerTool
from openhands.tools.terminal import TerminalTool
from pydantic import SecretStr

from codefactory.agent.types import ModelEndpoint
from codefactory.contracts import AgentProfile, ModelRef

_TOOL_NAMES = {
    "terminal": TerminalTool.name,
    "file_editor": FileEditorTool.name,
    "task_tracker": TaskTrackerTool.name,
}


def model_route(model: str) -> str:
    """The LiteLLM route for a Vizhi model name.

    Always the OpenAI-compatible provider: Vizhi names such as ``huggingface/meta-llama/...`` contain slashes that
    LiteLLM would otherwise read as its own provider prefix and call that provider directly.
    """
    return f"openai/{model}"


def api_base(base_url: str) -> str:
    """Vizhi's OpenAI-compatible base: the host plus ``/v1`` (settings hold the host only)."""
    base = base_url.rstrip("/")
    return base if base.endswith("/v1") else f"{base}/v1"


def prices_per_token(ref: ModelRef) -> tuple[float | None, float | None]:
    """USD per input and output token from the profile's per-million prices (contracts 1.1.0).

    LiteLLM does not know Vizhi's model names, so without prices every cost reads as 0 and the budget limit can
    never trigger (M5a spike). None means unknown.
    """
    return _per_token(ref.input_cost_per_mtok), _per_token(ref.output_cost_per_mtok)


def _per_token(per_million: float | None) -> float | None:
    return per_million / 1_000_000 if per_million is not None else None


def vizhi_tags(*, task_id: str, profile: str) -> str:
    return f"codefactory,task-{task_id},profile-{profile}"


def build_llm(
    profile: AgentProfile,
    *,
    task_id: str,
    base_url: str | None = None,
    api_key: SecretStr | None = None,
    endpoint: ModelEndpoint | None = None,
) -> LLM:
    """The agent's model client. ``endpoint`` (the model proxy and a per-task token, step 5) replaces ``base_url`` and
    ``api_key``, so the long-lived key never travels to the sandbox (D-16). One of the two must be given."""
    ref = profile.model
    if endpoint is not None:
        base_url, api_key = endpoint.base_url, endpoint.api_key
    if not base_url or api_key is None:
        raise ValueError("build_llm needs base_url and api_key, or an endpoint")
    cost_in, cost_out = prices_per_token(ref)
    return LLM(
        usage_id="agent",
        model=model_route(ref.model),
        base_url=api_base(base_url),
        api_key=api_key,
        native_tool_calling=True,
        temperature=ref.temperature,
        max_output_tokens=ref.max_output_tokens,
        input_cost_per_token=cost_in,
        output_cost_per_token=cost_out,
        extra_headers={"X-Vizhi-Tags": vizhi_tags(task_id=task_id, profile=profile.name)},
    )


def build_agent(profile: AgentProfile, llm: LLM) -> Agent:
    """The default OpenHands coding agent, restricted to the profile's tools, without a browser (brief §2, §4.4)."""
    register_default_tools(enable_browser=False)
    tools = [Tool(name=_TOOL_NAMES[name]) for name in profile.tools]
    condenser = get_default_condenser(llm.model_copy(update={"usage_id": "condenser"})) if profile.condenser else None
    return Agent(llm=llm, tools=tools, system_prompt_kwargs={"cli_mode": True}, condenser=condenser)
