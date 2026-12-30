"""The task framing prompt (brief §4.5)."""

from __future__ import annotations

from collections.abc import Collection
from importlib.resources import files

_TEMPLATE_FILE = "task.md"
_ANSWER_TEMPLATE_FILE = "answer.md"


TOOLS = ("cf-live", "cf-preview", "cf-attack")
"""Code Factory's own commands. They are in its image; a task that runs directly on a user's computer has cf-attack
only, and an image of the user's own perhaps none."""
KEPT = "kept"
"""Not a command: an app the agent leaves running stays for the user to open."""
PROGRAMS = {
    "node": "Node",
    "python3": "Python",
    "npm": "npm",
    "pnpm": "pnpm",
    "yarn": "yarn",
    "git": "git",
    "rg": "ripgrep",
    "cc": "a C compiler",
}
"""What the prompt says is available, by the command that is there."""
_IF, _ELSE, _END = "<!-- if ", "<!-- else -->", "<!-- end -->"


def load_template(expect: str = "changes") -> str:
    name = _ANSWER_TEMPLATE_FILE if expect == "answer" else _TEMPLATE_FILE
    return files("codefactory.agent").joinpath("prompts", name).read_text(encoding="utf-8")


def compact_system_prompt() -> str:
    """The short system prompt (``AgentProfile.system_prompt: compact``, D-100)."""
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


def for_tools(template: str, there: Collection[str]) -> str:
    """The template's lines for what is there: those after ``<!-- if a !b -->`` when a is and b is not, else those
    after ``<!-- else -->``."""
    lines: list[str] = []
    shown = True
    for line in template.splitlines():
        if line.startswith(_IF):
            names = line.removeprefix(_IF).removesuffix("-->").split()
            shown = all((name.removeprefix("!") in there) != name.startswith("!") for name in names)
        elif line == _ELSE:
            shown = not shown
        elif line == _END:
            shown = True
        elif shown:
            lines.append(line)
    return "\n".join(lines)


def render_task_prompt(
    *,
    prompt: str,
    workdir: str,
    prompt_additions: str = "",
    expect: str = "changes",
    max_steps: int | None = None,
    commands: Collection[str] | None = None,
) -> str:
    """Fill the template (``expect="answer"``: the read-only question template). Uses plain replacement, so braces in
    the user's prompt are kept as written. ``commands``: which of ``TOOLS`` and ``PROGRAMS`` the sandbox has, and
    ``KEPT``; None: all, as in Code Factory's image."""
    additions = f"\n{prompt_additions.strip()}\n" if prompt_additions.strip() else ""
    there = (*TOOLS, *PROGRAMS, KEPT) if commands is None else commands
    programs = [said for command, said in PROGRAMS.items() if command in there]
    return (
        for_tools(load_template(expect), there)
        .replace("{programs}", ", ".join(programs) or "look for yourself (`command -v`)")
        .replace("{workdir}", workdir)
        .replace("{max_steps}", str(max_steps) if max_steps is not None else "a limited number of")
        .replace("{prompt_additions}", additions)
        .replace("{prompt}", prompt.strip())  # last, so a prompt containing "{workdir}" is not rewritten
        .rstrip()
        + "\n"
    )
