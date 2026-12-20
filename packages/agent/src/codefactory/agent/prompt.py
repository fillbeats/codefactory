"""The task framing prompt (brief §4.5)."""

from __future__ import annotations

from importlib.resources import files

_TEMPLATE_FILE = "task.md"
_ANSWER_TEMPLATE_FILE = "answer.md"


def load_template(expect: str = "changes") -> str:
    name = _ANSWER_TEMPLATE_FILE if expect == "answer" else _TEMPLATE_FILE
    return files("codefactory.agent").joinpath("prompts", name).read_text(encoding="utf-8")


def render_task_prompt(*, prompt: str, workdir: str, prompt_additions: str = "", expect: str = "changes") -> str:
    """Fill the template (``expect="answer"``: the read-only question template). Uses plain replacement, so braces in
    the user's prompt are kept as written."""
    additions = f"\n{prompt_additions.strip()}\n" if prompt_additions.strip() else ""
    return (
        load_template(expect)
        .replace("{workdir}", workdir)
        .replace("{prompt_additions}", additions)
        .replace("{prompt}", prompt.strip())  # last, so a prompt containing "{workdir}" is not rewritten
        .rstrip()
        + "\n"
    )
