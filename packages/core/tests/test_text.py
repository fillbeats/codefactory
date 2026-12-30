from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

from codefactory.core import printable, storable_json, storable_text
from codefactory.core.text import MAX_JSON_DEPTH, json_bytes, parse_json, parse_object, parse_time


def test_printable_drops_terminal_escapes_and_bidi_overrides() -> None:
    hostile = "done\x1b]52;c;ZXZpbA==\x07 ok\x1b[2J\u202ereversed\r"
    assert printable(hostile) == "done]52;c;ZXZpbA== ok[2Jreversed"


def test_printable_keeps_newlines_tabs_and_unicode() -> None:
    assert printable("a\tb\nçé 日本 ✓") == "a\tb\nçé 日本 ✓"


def test_what_postgres_cannot_hold_is_replaced() -> None:
    assert storable_text("plain é 日本 🎉") == "plain é 日本 🎉"
    assert storable_text("a\x00b") == "a\ufffdb"
    assert storable_text("half \ud83c of a pair") == "half \ufffd of a pair"
    odd = {"k\x00": ["\x00", {"n": float("nan"), "i": float("-inf"), "f": 1.5, "b": True, "z": None}], "n": 3}
    assert storable_json(odd) == {"k\ufffd": ["\ufffd", {"n": None, "i": None, "f": 1.5, "b": True, "z": None}], "n": 3}


@pytest.mark.parametrize("depth", [MAX_JSON_DEPTH + 1, 5_000, 200_000])
@pytest.mark.parametrize("text", ["[", '{"a":'])
def test_json_that_is_nested_too_deep_is_only_a_value_error(text: str, depth: int) -> None:
    with pytest.raises(ValueError):
        parse_json(text * depth)
    with pytest.raises(ValueError, match="too deep"):
        parse_json(text * depth + "1" + ("]" if text == "[" else "}") * depth)


def test_json_is_read_as_json_loads_reads_it() -> None:
    for value in (None, 1, "x", [], {}, {"a": [{"b": [1, 2.5, None, True, "é"]}]}, [[["deep"] * 3] * 3] * 3):
        assert parse_json(json.dumps(value)) == value
        assert parse_json(json.dumps(value).encode()) == value
    fine = "[" * MAX_JSON_DEPTH + "]" * MAX_JSON_DEPTH
    assert parse_json(fine) == json.loads(fine)
    with pytest.raises(ValueError):
        parse_json('{"a": %s}' % ("9" * 5000))  # more digits than Python turns into a number


# Files Code Factory wrote itself, the answers of a cluster's API server, and tools for tests.
_TRUSTED = {"text.py", "mock_model.py", "kubernetes.py", "kubernetes_config.py", "testing.py"}


def test_nothing_else_reads_json_with_the_second_error() -> None:
    root = Path(__file__).parents[3]
    sources = [p for top in ("packages", "apps") for p in root.glob(f"{top}/*/src/**/*.py") if p.name not in _TRUSTED]
    assert len(sources) > 100
    found = [str(p.relative_to(root)) for p in sources if re.search(r"json\.loads?\(", p.read_text())]
    assert found == [], "use codefactory.core.text.parse_json"


def test_json_for_another_server_has_no_half_characters() -> None:
    value = {"a": ["\ud83d", "whole 🎉", "\udfff x"], "\ud800": "zero \x00", "n": 1.5}
    written = json_bytes(value)
    assert json.loads(written) == {"a": ["\ufffd", "whole 🎉", "\ufffd x"], "\ufffd": "zero \x00", "n": 1.5}
    assert b"\\ud" not in written
    assert json_bytes({"a": "é"}) == '{"a": "é"}'.encode()


def test_no_answer_of_another_server_is_read_with_the_second_error() -> None:
    """``response.json()`` is ``json.loads``. The one left reads a sandbox's answer where every error is expected."""
    root = Path(__file__).parents[3]
    sources = [p for top in ("packages", "apps") for p in root.glob(f"{top}/*/src/**/*.py") if p.name != "testing.py"]
    found = [p.name for p in sources if re.search(r"\b(r|response|answer|reply)\.json\(\)", p.read_text())]
    assert found == ["bounded.py"], "use codefactory.core.text.parse_object or parse_json"


@pytest.mark.parametrize(
    "text", ["", "<html>", "null", "[]", "[{}]", "5", '"a"', b"\xff\x00", "[" * 100_000, '{"a":' * 9000]
)
def test_an_answer_that_is_no_object_is_an_empty_one(text: str | bytes) -> None:
    assert parse_object(text) == {}
    assert parse_object('{"a": [1]}') == {"a": [1]}


def test_a_time_needs_its_zone() -> None:
    assert parse_time("2026-12-30T10:00:00Z") == datetime(2026, 12, 30, 10, tzinfo=UTC)
    for text in ("2026-12-30T10:00:00", "2026-12-30", "soon", ""):
        with pytest.raises(ValueError):
            parse_time(text)
