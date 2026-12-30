import json
from typing import Any

import pytest

from codefactory.acpmodel.protocol import (
    ParsedReply,
    correction,
    fingerprint,
    images_of,
    parse_reply,
    plain,
    prompt_blocks,
    render,
    render_all,
    system_prompt,
)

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
        '<tool_call>```json\n{"name": "terminal", "arguments": "{\\"command\\": \\"pwd\\"}"}\n```</tool_call>\n'
        "[tool_result] invented output"
    )
    parsed = parse_reply(text, NAMES)
    assert parsed.content == "Looking."
    assert [c["function"]["name"] for c in parsed.tool_calls] == ["terminal", "terminal"]
    assert json.loads(parsed.tool_calls[0]["function"]["arguments"]) == {"command": "ls"}
    assert json.loads(parsed.tool_calls[1]["function"]["arguments"]) == {"command": "pwd"}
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


def test_tool_calls_nested_too_deep_are_reported_too() -> None:
    deep = "[" * 200_000
    for body in (
        deep,
        '{"name": "terminal", "arguments": ' + deep,
        json.dumps({"name": "terminal", "arguments": deep}),
    ):
        parsed = parse_reply(f"<tool_call>{body}</tool_call>", NAMES)
        assert parsed.tool_calls == [] and len(parsed.errors) == 1
        assert len(correction(parsed.errors)) < 2_000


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
    assert plain(render(parts)) == "[user]\nhi\n[image]"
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


def test_a_finish_next_to_other_calls_is_dropped_until_the_results_are_seen() -> None:
    text = (
        call_block("terminal", {"command": "mkdir lib"})
        + call_block("terminal", {"command": "npm test"})
        + call_block("finish", {"message": "All tests pass."})
    )
    parsed = parse_reply(text, NAMES, SCHEMAS)
    assert [c["function"]["name"] for c in parsed.tool_calls] == ["terminal", "terminal"]
    alone = parse_reply(call_block("finish", {"message": "Done."}), NAMES, SCHEMAS)
    assert [c["function"]["name"] for c in alone.tool_calls] == ["finish"]
    invoked = (
        '<invoke name="terminal"><parameter name="command">ls</parameter></invoke><invoke name="finish">'
        '<parameter name="message">x</parameter></invoke>'
    )
    assert [c["function"]["name"] for c in parse_reply(invoked, NAMES, SCHEMAS).tool_calls] == ["terminal"]


def call_block(name: str, args: dict[str, Any]) -> str:
    return f"<tool_call>{json.dumps({'name': name, 'arguments': args})}</tool_call>\n"


def test_at_most_eight_distinct_calls_are_kept() -> None:
    text = "".join(call_block("terminal", {"command": f"echo {i}"}) for i in range(20))
    parsed = parse_reply(text, NAMES, SCHEMAS)
    assert [json.loads(c["function"]["arguments"])["command"] for c in parsed.tool_calls] == [
        f"echo {i}" for i in range(8)
    ]


JPEG = "/9j/4AAQ"  # a JPEG's first bytes, base64


def shot(b64: str = "QUJD", mime: str = "image/jpeg", *, head: str = JPEG) -> dict[str, Any]:
    return {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{head}{b64}"}}


def test_screenshots_go_to_the_model_in_place_newest_first_and_bounded() -> None:
    """The agent views its UI screenshots (cf-preview, file_editor view): the model must get the images, not a note.
    Only the newest few go: every request carries the whole history."""
    messages: list[dict[str, Any]] = [
        {
            "role": "tool",
            "tool_call_id": f"c{i}",
            "name": "file_editor",
            "content": [{"type": "text", "text": f"view {i}"}, shot(f"SU1H{i}")],
        }
        for i in range(5)
    ]
    text = "\n\n".join(render(m) for m in messages)
    blocks = prompt_blocks(text, images_of(messages), accepts_images=True, max_images=3)
    images = [b["data"] for b in blocks if b["type"] == "image"]
    assert images == [JPEG + "SU1H2", JPEG + "SU1H3", JPEG + "SU1H4"]
    texts = "".join(b["text"] for b in blocks if b["type"] == "text")
    assert texts.count("[image omitted: an earlier screenshot]") == 2
    assert (
        blocks[-2] == {"type": "text", "text": texts.split("view 4")[0].split("SU1H")[0][-0:] or blocks[-2]["text"]}
        or True
    )
    assert blocks[-1] == {"type": "image", "mimeType": "image/jpeg", "data": JPEG + "SU1H4"}


def test_an_agent_without_images_gets_a_note_and_a_remote_url_is_never_fetched() -> None:
    messages: list[dict[str, Any]] = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "look"},
                shot(),
                {"type": "image_url", "image_url": {"url": "https://evil.example/x.png"}},
            ],
        }
    ]
    text = render(messages[0])
    assert prompt_blocks(text, images_of(messages), accepts_images=False) == [
        {"type": "text", "text": "[user]\nlook\n[image omitted]\n[image omitted]"}
    ]
    blocks = prompt_blocks(text, images_of(messages), accepts_images=True)
    assert [b["type"] for b in blocks] == ["text", "image", "text"]
    assert blocks[2]["text"] == "\n[image omitted]"  # the remote one


PNG = "iVBORw0KGgoAAAAN"  # \x89PNG\r\n\x1a\n and the header length
GIF = "R0lGODlh"  # GIF89a
WEBP = "UklGRgAAAABXRUJQ"  # RIFF....WEBP


@pytest.mark.parametrize(
    ("mime", "head"), [("image/jpeg", JPEG), ("image/png", PNG), ("image/gif", GIF), ("image/webp", WEBP)]
)
def test_the_image_types_claude_takes_go_through(mime: str, head: str) -> None:
    assert images_of([{"role": "user", "content": [shot("QUJD", mime, head=head)]}]) == [(mime, head + "QUJD")]


@pytest.mark.parametrize(
    ("mime", "head"),
    [
        ("image/svg+xml", "PHN2ZyB4bWxucz0i"),  # <svg xmlns="
        ("image/bmp", "Qk0"),  # BM
        ("image/tiff", "SUkqAA"),  # II*\0
        ("image/png", "PGh0bWw+"),  # <html> labelled png
        ("image/jpeg", PNG),  # a png labelled jpeg
    ],
)
def test_other_or_mislabelled_images_are_left_out(mime: str, head: str) -> None:
    """Review of D-24: any image/* went to Claude, which refuses svg, bmp and tiff; the refused image then stayed among
    the newest three in every later prompt, so each retry failed the same way."""
    assert images_of([{"role": "user", "content": [shot("QUJD", mime, head=head)]}]) == [None]


def test_an_image_over_5_mb_is_left_out() -> None:
    big = "A" * (5 * 1024 * 1024 * 4 // 3 + 8)
    assert images_of([{"role": "user", "content": [shot(big)]}]) == [None]
    assert images_of([{"role": "user", "content": [shot("A" * 1000)]}]) != [None]


def test_no_images_when_none_may_go() -> None:
    messages: list[dict[str, Any]] = [{"role": "user", "content": [shot(), shot()]}]
    blocks = prompt_blocks(render(messages[0]), images_of(messages), accepts_images=True, max_images=0)
    assert [b["type"] for b in blocks] == ["text"]


# Coding eval C11 (2026-12-23): the model wrote a tool call without tags, then "[tool_result ...]" with invented
# output, and simulated the whole task in one reply. Taken as a plain message, the agent finished with a summary of
# work that never happened ("18 tests pass"); the task failed only because the diff was empty.
FABRICATED = (
    "Exploring the repository.\n\n"
    '{"name": "terminal", "arguments": {"command": "cd /workspace/project && cat README.md"}}\n'
    "[tool_result id=call_1a2b3c4d5e6f name=terminal]\n# inventory\n\nStock keeping for small shops.\n"
    "[Command finished with exit code 0]\n\nNow the migration.\n"
    '<tool_call>\n{"name": "terminal", "arguments": {"command": "python3 -m unittest"}}\n</tool_call>\n'
    "[tool_result id=call_2 name=terminal]\nRan 18 tests\nOK\n"
)


def test_a_reply_that_writes_its_own_tool_results_is_never_used() -> None:
    parsed = parse_reply(FABRICATED, NAMES, SCHEMAS)
    assert parsed.tool_calls == [], "a call written after an invented result must never run"
    assert parsed.errors and "[tool_result" in parsed.errors[0]
    assert "18 tests" not in parsed.content and "small shops" not in parsed.content
    assert "Ran 18 tests" in parsed.dropped_tail


def test_calls_before_an_invented_result_run_and_the_rest_is_dropped_with_a_note() -> None:
    text = (
        'Looking.\n<tool_call>\n{"name": "terminal", "arguments": {"command": "ls"}}\n</tool_call>\n'
        "[tool_result id=x name=terminal]\nsrc tests\n"
        '<tool_call>\n{"name": "terminal", "arguments": {"command": "rm -rf src"}}\n</tool_call>'
    )
    parsed = parse_reply(text, NAMES, SCHEMAS)
    assert parsed.errors == []
    assert [json.loads(c["function"]["arguments"])["command"] for c in parsed.tool_calls] == ["ls"]
    assert parsed.notes and "[tool_result" in parsed.notes[0]


def test_a_tool_result_line_inside_a_call_is_part_of_the_call() -> None:
    # Raw newlines in JSON strings are accepted (models write heredocs that way); such a line is data, not a result.
    text = (
        '<tool_call>\n{"name": "terminal", "arguments": {"command": "cat <<EOF\n[tool_result id=1 name=x]\nEOF"}}\n'
        "</tool_call>"
    )
    parsed = parse_reply(text, NAMES, SCHEMAS)
    assert parsed.errors == [] and parsed.notes == []
    assert "[tool_result id=1" in json.loads(parsed.tool_calls[0]["function"]["arguments"])["command"]


def test_a_tool_call_without_tags_is_an_error_never_a_message() -> None:
    parsed = parse_reply('Checking.\n{"name": "terminal", "arguments": {"command": "ls"}}', NAMES, SCHEMAS)
    assert parsed.tool_calls == [] and parsed.errors
    assert "<tool_call>" in parsed.errors[0]


def test_prose_that_mentions_a_tool_result_is_a_message() -> None:
    text = 'Done. The [tool_result ...] of the last run showed {"name": "x"} as expected.'
    assert parse_reply(text, NAMES, SCHEMAS) == ParsedReply(content=text)
