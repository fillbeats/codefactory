"""Event mapping on events recorded from the real agent-server 1.73.1 (scratch spike, M5a)."""

import json
from pathlib import Path
from typing import Any

import pytest

from codefactory.agent.mapping import RAW_STRING_MAX_CHARS, finish_message, is_agent_step, map_record, slim_raw
from codefactory.agent.native import map_codex_event
from codefactory.contracts import TaskEventKind
from codefactory.core import redact_record

SAMPLES = Path(__file__).parent / "samples"


def load(name: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in (SAMPLES / f"{name}.jsonl").read_text().splitlines() if line.strip()]


def kinds(records: list[dict[str, Any]]) -> list[TaskEventKind]:
    return [m.kind for r in records for m in map_record(r)]


def test_basic_run_maps_to_the_expected_story() -> None:
    assert kinds(load("basic")) == [
        TaskEventKind.agent_message,  # "Let me look at the repository."
        TaskEventKind.command,
        TaskEventKind.command_output,
        TaskEventKind.agent_message,  # "I'll add the file."
        TaskEventKind.command,
        TaskEventKind.command_output,
        TaskEventKind.agent_message,  # the finish message
    ]


def test_command_and_output_summaries() -> None:
    mapped = [m for r in load("basic") for m in map_record(r)]
    commands = [m for m in mapped if m.kind is TaskEventKind.command]
    outputs = [m for m in mapped if m.kind is TaskEventKind.command_output]
    assert commands[0].summary == "ls -la && cat README.md"
    assert outputs[0].summary.startswith("exit 0")
    assert outputs[0].data["exit_code"] == 0
    assert outputs[1].summary == "exit 0 · ?? HELLO.md"  # agent-server footer lines are skipped
    assert len(outputs[0].data["output_tail"]) <= 2000


def test_finish_message_and_steps() -> None:
    records = load("basic")
    messages = [m for r in records if (m := finish_message(r)) is not None]
    assert messages == ["Added HELLO.md with a greeting. Verified with git status."]
    assert sum(is_agent_step(r) for r in records) == 3


@pytest.mark.parametrize(("sample", "code"), [("budget", "MaxBudgetReached"), ("iterations", "MaxIterationsReached")])
def test_run_limits_become_error_events(sample: str, code: str) -> None:
    errors = [m for r in load(sample) for m in map_record(r) if m.kind is TaskEventKind.error]
    assert [e.data.get("code") for e in errors] == [code]
    assert errors[0].summary.startswith("Stopped:")


def test_interrupt_is_an_error_event_for_the_tool() -> None:
    errors = [m for r in load("interrupt") for m in map_record(r) if m.kind is TaskEventKind.error]
    assert len(errors) == 1
    assert "interrupted" in errors[0].summary.lower()
    assert errors[0].data == {"tool": "terminal"}


def test_noise_maps_to_nothing() -> None:
    for name in ("basic", "pause", "interrupt"):
        for r in load(name):
            if r["_class"] in ("ConversationStateUpdateEvent", "SystemPromptEvent", "PauseEvent", "InterruptEvent"):
                assert map_record(r) == []


def test_user_message_is_not_echoed() -> None:
    user = [r for r in load("basic") if r["_class"] == "MessageEvent"]
    assert user and all(map_record(r) == [] for r in user)


def test_file_editor_actions() -> None:
    def action(cmd: str) -> dict[str, Any]:
        return {
            "_class": "ActionEvent",
            "source": "agent",
            "tool_name": "file_editor",
            "thought": [],
            "action": {"command": cmd, "path": "/workspace/project/src/a.py"},
        }

    assert map_record(action("str_replace"))[0].kind is TaskEventKind.file_edit
    assert map_record(action("str_replace"))[0].summary == "edited /workspace/project/src/a.py"
    assert map_record(action("create"))[0].summary.startswith("created ")
    assert map_record(action("view"))[0].kind is TaskEventKind.other


def test_task_tracker_progress() -> None:
    r = {
        "_class": "ActionEvent",
        "source": "agent",
        "tool_name": "task_tracker",
        "thought": [],
        "action": {
            "command": "plan",
            "task_list": [
                {"title": "a", "status": "done"},
                {"title": "b", "status": "todo"},
                {"title": "c", "status": "in_progress"},
            ],
        },
    }
    (m,) = map_record(r)
    assert (m.kind, m.summary, m.data["done"], m.data["total"]) == (TaskEventKind.plan, "1 of 3 steps done", 1, 3)


def test_secrets_in_commands_are_redacted() -> None:
    token = "ghp_" + "a" * 36
    r = {
        "_class": "ActionEvent",
        "source": "agent",
        "tool_name": "terminal",
        "thought": [],
        "action": {"command": f"git push https://x:{token}@github.com/o/r"},
    }
    mapped = map_record(r)[0]
    assert token not in mapped.summary
    assert token not in json.dumps(mapped.data)


@pytest.mark.parametrize(
    "raw",
    [
        {},
        {"_class": "ActionEvent", "action": "not a dict"},
        {"_class": "Mystery"},
        {"_class": "ObservationEvent", "observation": None, "tool_name": "terminal"},
    ],
)
def test_never_raises(raw: dict[str, Any]) -> None:
    out = map_record(raw)
    assert all(m.kind in TaskEventKind for m in out)


GITHUB = "ghp_abcdefghijklmnopqrstuvwxyz0123456789"


def told(raw: dict[str, Any]) -> str:
    return "".join(json.dumps(redact_record(m.data)) + m.summary for m in map_record(raw))


@pytest.mark.parametrize("after", [2000 - len(GITHUB) + 1, 1990, 110, 90, 0])
def test_a_token_across_the_cut_is_not_told_in_part(after: int) -> None:
    """Cut first and masked then, everything but its first letter was sent: nothing recognises that as a token."""
    for output in (f"{GITHUB}\n{'x' * after}", f"{'y' * after} {GITHUB}"):
        content = [{"type": "text", "text": output}]
        raw = {"_class": "ObservationEvent", "tool_name": "terminal", "observation": {"content": content}}
        assert not any(GITHUB[at : at + 8] in told(raw) for at in range(len(GITHUB) - 8))
        codex = {"type": "command_execution", "aggregated_output": output, "exit_code": 0}
        mapped = map_codex_event({"type": "item.completed", "item": codex})
        said = "".join(json.dumps(m.data) + m.summary for m in mapped)
        assert mapped and not any(GITHUB[at : at + 8] in said for at in range(len(GITHUB) - 8))
    long = "y" * (RAW_STRING_MAX_CHARS - 20) + " " + GITHUB + "z" * 100
    assert GITHUB[:10] not in slim_raw({"_class": "X", "text": long})["text"]


def test_a_token_in_a_files_name_is_masked() -> None:
    for command in ("view", "create"):
        action = {"command": command, "path": f"/w/{GITHUB}.txt"}
        assert GITHUB not in told({"_class": "ActionEvent", "tool_name": "file_editor", "action": action})
    changes = [{"path": f"{GITHUB}.py", "kind": "update"}]
    mapped = map_codex_event({"type": "item.completed", "item": {"type": "file_change", "changes": changes}})
    assert mapped[0].summary == "edited [REDACTED].py"


def test_unknown_events_are_other() -> None:
    assert map_record({"_class": "BrandNewEvent"})[0].kind is TaskEventKind.other


def test_slim_raw_drops_full_state_and_caps_strings() -> None:
    full = next(r for r in load("basic") if r.get("key") == "full_state")
    assert slim_raw(full)["value"] == "<omitted: full_state>"
    big = slim_raw({"_class": "X", "text": "y" * 50_000})
    assert len(big["text"]) < 21_000
