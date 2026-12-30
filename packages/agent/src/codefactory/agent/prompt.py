"""The task framing prompt (brief §4.5)."""

from __future__ import annotations

from importlib.resources import files

_TEMPLATE_FILE = "task.md"
_ANSWER_TEMPLATE_FILE = "answer.md"


def load_template(expect: str = "changes") -> str:
    name = _ANSWER_TEMPLATE_FILE if expect == "answer" else _TEMPLATE_FILE
    return files("codefactory.agent").joinpath("prompts", name).read_text(encoding="utf-8")


def compact_system_prompt() -> str:
    """The short system prompt (``AgentProfile.system_prompt: compact``, D-45)."""
    return files("codefactory.agent").joinpath("prompts", "system_compact.md").read_text(encoding="utf-8").strip()


# Sent when an answer task reaches its step limit: one last short run in which the agent must answer (the engine
# allows it only a few more steps).
ANSWER_WRAP_UP = (
    "You have reached the step limit. Stop exploring now and do not run any more commands. Call the finish tool "
    "with your best answer to the question, based only on what you have already read; say briefly what you could "
    "not check."
)


# Sent when a coding task reaches its step limit: the work so far is kept, so the agent must stop and report.
CHANGE_WRAP_UP = (
    "You have reached the step limit. Stop now and do not run any more commands. Call the finish tool with a short "
    "summary of what you changed, which files, how you verified it, and anything left undone."
)


def render_task_prompt(
    *, prompt: str, workdir: str, prompt_additions: str = "", expect: str = "changes", max_steps: int | None = None
) -> str:
    """Fill the template (``expect="answer"``: the read-only question template). Uses plain replacement, so braces in
    the user's prompt are kept as written."""
    additions = f"\n{prompt_additions.strip()}\n" if prompt_additions.strip() else ""
    return (
        load_template(expect)
        .replace("{workdir}", workdir)
        .replace("{max_steps}", str(max_steps) if max_steps is not None else "a limited number of")
        .replace("{prompt_additions}", additions)
        .replace("{prompt}", prompt.strip())  # last, so a prompt containing "{workdir}" is not rewritten
        .rstrip()
        + "\n"
    )
