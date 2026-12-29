from __future__ import annotations

from codefactory.core import printable, storable_json, storable_text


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
