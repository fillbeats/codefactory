from __future__ import annotations

from codefactory.core import printable


def test_printable_drops_terminal_escapes_and_bidi_overrides() -> None:
    hostile = "done\x1b]52;c;ZXZpbA==\x07 ok\x1b[2J\u202ereversed\r"
    assert printable(hostile) == "done]52;c;ZXZpbA== ok[2Jreversed"


def test_printable_keeps_newlines_tabs_and_unicode() -> None:
    assert printable("a\tb\nçé 日本 ✓") == "a\tb\nçé 日本 ✓"
