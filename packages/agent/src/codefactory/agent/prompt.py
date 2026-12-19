"""The task framing prompt (brief §4.5)."""

from __future__ import annotations

from importlib.resources import files

_TEMPLATE_FILE = "task.md"


def load_template() -> str:
    return files("codefactory.agent").joinpath("prompts", _TEMPLATE_FILE).read_text(encoding="utf-8")


def render_task_prompt(*, prompt: str, workdir: str, prompt_additions: str = "") -> str:
    """Fill the template. Uses plain replacement, so braces in the user's prompt are kept as written."""
    additions = f"\n{prompt_additions.strip()}\n" if prompt_additions.strip() else ""
    return (
        load_template()
        .replace("{workdir}", workdir)
        .replace("{prompt_additions}", additions)
        .replace("{prompt}", prompt.strip())  # last, so a prompt containing "{workdir}" is not rewritten
        .rstrip()
        + "\n"
    )
