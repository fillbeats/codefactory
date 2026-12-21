import json
from typing import Any

from codefactory.acpmodel.protocol import correction, fingerprint, parse_reply, render, render_all, system_prompt

TOOLS = [
    {"type": "function", "function": {"name": "terminal", "description": "Run", "parameters": {"type": "object"}}},
    {"type": "function", "function": {"name": "finish", "description": "Done", "parameters": {"type": "object"}}},
]
NAMES = {"terminal", "finish"}


def test_a_reply_without_tool_calls_is_plain_content() -> None:
    parsed = parse_reply("  All done.  ", NAMES)
    assert parsed.content == "All done."
    assert parsed.tool_calls == []
    assert parsed.errors == []


def test_tool_calls_become_openai_tool_calls_and_text_after_them_is_dropped() -> None:
    text = (
        'Looking.\n<tool_call>\n{"name": "terminal", "arguments": {"command": "ls"}}\n</tool_call>\n'
        '<tool_call>```json\n{"name": "finish", "arguments": "{\\"message\\": \\"ok\\"}"}\n```</tool_call>\n'
        "[tool_result] invented output"
    )
    parsed = parse_reply(text, NAMES)
    assert parsed.content == "Looking."
    assert [c["function"]["name"] for c in parsed.tool_calls] == ["terminal", "finish"]
    assert json.loads(parsed.tool_calls[0]["function"]["arguments"]) == {"command": "ls"}
    assert json.loads(parsed.tool_calls[1]["function"]["arguments"]) == {"message": "ok"}
    assert parsed.tool_calls[0]["id"] != parsed.tool_calls[1]["id"]
    assert parsed.dropped_tail == "[tool_result] invented output"
    assert parsed.errors == []


def test_bad_tool_calls_are_reported_not_guessed() -> None:
    text = (
        "<tool_call>{not json}</tool_call>"
        '<tool_call>{"name": "browser", "arguments": {}}</tool_call>'
        '<tool_call>{"name": "terminal", "arguments": [1]}</tool_call>'
    )
    parsed = parse_reply(text, NAMES)
    assert parsed.tool_calls == []
    assert len(parsed.errors) == 3
    assert "unknown tool 'browser'" in parsed.errors[1]
    assert "Reply again" in correction(parsed.errors)


def test_an_unclosed_block_is_an_error() -> None:
    parsed = parse_reply('<tool_call>{"name": "terminal"', NAMES)
    assert parsed.errors and parsed.tool_calls == []


def test_system_prompt_carries_the_agents_prompt_the_tools_and_the_format() -> None:
    prompt = system_prompt([{"role": "system", "content": "You are OpenHands."}], TOOLS)
    assert prompt.startswith("You are OpenHands.")
    assert '"name": "terminal"' in prompt
    assert "<tool_call>" in prompt
    no_tools = system_prompt([{"role": "system", "content": "Summarize."}], [])
    assert "<tool_call>" not in no_tools and "No tools" in no_tools


def test_render_marks_roles_and_replays_tool_calls() -> None:
    call = {"id": "c1", "type": "function", "function": {"name": "terminal", "arguments": '{"command": "ls"}'}}
    assert render({"role": "assistant", "content": "Look.", "tool_calls": [call]}) == (
        '[assistant]\nLook.\n<tool_call>\n{"name": "terminal", "arguments": {"command": "ls"}}\n</tool_call>'
    )
    assert render({"role": "tool", "tool_call_id": "c1", "name": "terminal", "content": "a b"}) == (
        "[tool_result id=c1 name=terminal]\na b"
    )
    parts: dict[str, Any] = {
        "role": "user",
        "content": [{"type": "text", "text": "hi"}, {"type": "image_url", "image_url": {}}],
    }
    assert render(parts) == "[user]\nhi\n[image omitted]"
    assert render_all([{"role": "system", "content": "x"}, {"role": "user", "content": "y"}]) == "[user]\ny"


def test_fingerprints_ignore_tool_call_ids_but_not_content() -> None:
    def history(call_id: str, output: str) -> list[dict[str, object]]:
        call = {"id": call_id, "type": "function", "function": {"name": "terminal", "arguments": '{"command":"ls"}'}}
        return [
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": None, "tool_calls": [call]},
            {"role": "tool", "tool_call_id": call_id, "name": "terminal", "content": output},
        ]

    a, b, c = (
        fingerprint(history("x", "out"), TOOLS),
        fingerprint(history("y", "out"), TOOLS),
        fingerprint(history("x", "other"), TOOLS),
    )
    assert a == b
    assert a[:2] == c[:2] and a[2] != c[2]
    assert fingerprint(history("x", "out"), [])[0] != a[0]  # different tools, different conversation


def test_raw_newlines_inside_json_strings_are_accepted() -> None:
    # The model often writes a heredoc with literal newlines inside the "command" string: invalid strict JSON.
    text = (
        '<tool_call>\n{"name": "terminal", "arguments": '
        '{"command": "cat > a.txt <<\'EOF\'\nhello\n\tworld\nEOF"}}\n</tool_call>'
    )
    parsed = parse_reply(text, NAMES)
    assert parsed.errors == []
    assert json.loads(parsed.tool_calls[0]["function"]["arguments"]) == {
        "command": "cat > a.txt <<'EOF'\nhello\n\tworld\nEOF"
    }


SCHEMAS: dict[str, dict[str, Any]] = {
    "terminal": {
        "type": "object",
        "properties": {"command": {"type": "string"}, "timeout": {"type": "number"}, "is_input": {"type": "boolean"}},
    },
    "finish": {"type": "object", "properties": {"message": {"type": "string"}}},
}


def test_native_invoke_markup_is_understood_and_typed_by_the_schema() -> None:
    # Harness eval (after-fixes run, P2): this reply was taken as a plain message and the task "finished" empty.
    text = (
        'Looking around.\n<invoke name="terminal">\n<parameter name="command">cd /w && ls "a b"\n</parameter>\n'
        '<parameter name="timeout">30</parameter>\n<parameter name="is_input">false</parameter>\n</invoke>\n\n'
        '<invoke name="terminal">\n<parameter name="command">git status</parameter>\n</invoke>'
    )
    parsed = parse_reply(text, NAMES, SCHEMAS)
    assert parsed.errors == []
    assert parsed.content == "Looking around."
    args = [json.loads(c["function"]["arguments"]) for c in parsed.tool_calls]
    assert args == [{"command": 'cd /w && ls "a b"', "timeout": 30, "is_input": False}, {"command": "git status"}]


def test_invoke_inside_function_calls_and_unknown_tools() -> None:
    text = '<function_calls>\n<invoke name="browser"><parameter name="url">x</parameter></invoke>\n</function_calls>'
    parsed = parse_reply(text, NAMES, SCHEMAS)
    assert parsed.tool_calls == [] and "unknown tool 'browser'" in parsed.errors[0]
    assert parsed.content == ""


def test_call_markup_that_does_not_parse_is_an_error_never_a_message() -> None:
    for text in ("<function_calls>\n<invoke name=", 'I will run it.\n<invoke name="terminal">\n<parameter'):
        parsed = parse_reply(text, NAMES, SCHEMAS)
        assert parsed.tool_calls == [] and parsed.errors, text


def test_plain_prose_is_a_message() -> None:
    parsed = parse_reply("The task is done: I changed two files.", NAMES, SCHEMAS)
    assert parsed.errors == [] and parsed.tool_calls == []
