r"""No regular expression in Code Factory may take much longer than its text is long.

Most texts come from somewhere hostile: a sandbox's output, a machine's messages, an address, an app's headers. A
pattern that tries every way to split a text (`\s*;\s*x`, `[\w-]*key[\w-]*`) needs quadratic or cubic time, inside the
event loop everybody shares: 4,000 characters once took the log redaction 37 seconds. This finds every constant
pattern in the source, builds texts from the pattern's own words, classes and example matches, and measures them.
"""

from __future__ import annotations

import ast
import itertools
import re
import re._parser as _parser  # pyright: ignore[reportMissingImports]
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest

ROOT = Path(__file__).resolve().parents[3]
SOURCES = sorted([*ROOT.glob("packages/*/src/**/*.py"), *ROOT.glob("apps/*/src/**/*.py")])
FUNCTIONS = {"compile", "match", "search", "fullmatch", "sub", "subn", "findall", "finditer", "split"}

SMALL, LARGE = 1_000, 8_000
ENOUGH_S = 0.004
"""Below this the clock says nothing about growth."""
GROWTH = 4 * LARGE / SMALL
"""A linear pattern takes 8 times as long for 8 times the text, a quadratic one 64 times."""


def _constant(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _flags(call: ast.Call) -> int:
    names = {n.attr for a in [*call.args[1:], *(k.value for k in call.keywords)] for n in ast.walk(a)
             if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == "re"}  # fmt: skip
    flags = 0
    for name in names:
        value = getattr(re, name, 0)
        flags |= int(value) if isinstance(value, re.RegexFlag) else 0
    return flags


def patterns() -> Iterator[tuple[str, str, int]]:
    for path in SOURCES:
        for node in ast.walk(ast.parse(path.read_text())):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in FUNCTIONS
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "re"
                and node.args
            ):
                pattern = _constant(node.args[0])
                if pattern is not None:
                    yield f"{path.relative_to(ROOT)}:{node.lineno}", pattern, _flags(node)


def words(pattern: str) -> list[str]:
    """Texts that lead into the pattern: its literal runs, and one character for each of its classes."""
    plain = re.sub(r"\\[bBAZ]|\(\?[:=!>]|\(\?<[=!]|\(\?P<\w+>|\(\?[a-z]+\)", " ", pattern)
    found = [re.sub(r"\\(.)", r"\1", w) for w in re.findall(r"(?:[\w<>/=\"'@#`:;,.-]|\\[-.\[\]{}*+?|/])+", plain)]
    singles = [" ", "a", "1", "-", ".", "_", "\n", ";", "=", '"', "/", "A"]
    return list(dict.fromkeys([w for w in found if w and len(w) < 40][:14] + singles))


def _example(items: Any) -> list[str]:
    """The pieces of one text the parsed pattern matches (roughly): each class by a member, each repeat once."""
    out: list[str] = []
    for op, arg in items:
        name = str(op)
        if name == "LITERAL":
            out.append(chr(arg))
        elif name == "IN":
            inside: list[tuple[str, Any]] = [(str(o), a) for o, a in arg]
            negated = inside and inside[0][0] == "NEGATE"
            first: tuple[str, Any] = next((pair for pair in inside if pair[0] != "NEGATE"), ("", cast(Any, 0)))
            space = first[0] == "CATEGORY" and "SPACE" in str(first[1]) and "NOT" not in str(first[1])
            out.append(
                "a" if negated else " " if space else chr(first[1]) if first[0] == "LITERAL"
                else chr(first[1][0]) if first[0] == "RANGE" else "1"
            )  # fmt: skip
        elif name in ("ANY", "NOT_LITERAL"):
            out.append("a")
        elif name in ("MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT"):
            low, high, inner = arg
            if high:
                out.append("".join(_example(inner)) * max(low, 1))
        elif name == "SUBPATTERN":
            out += _example(arg[-1])
        elif name == "ATOMIC_GROUP":
            out += _example(arg)
        elif name == "BRANCH":
            out += _example(arg[1][0])
    return out


def examples(pattern: str, flags: int = 0) -> list[str]:
    """Every beginning of an example match: repeated, each one starts the pattern again and leads it a bit further."""
    pieces = _example(cast(Any, _parser).parse(pattern, flags))
    return list(dict.fromkeys(p for p in ("".join(pieces[:n]) for n in range(1, len(pieces) + 1)) if 0 < len(p) < 80))


def hostile(pattern: str, flags: int = 0) -> Iterator[tuple[str, str]]:
    """(what comes before, what is repeated)."""
    parts = words(pattern)
    literals = [w for w in parts if len(w) > 1] or [""]
    begun = examples(pattern, flags)
    for start, pump in [("", b) for b in begun] + [(b, w) for b in begun[-12:] for w in (" ", "a", "1", "-", b[-1])]:
        yield start, pump
    for pump in parts:
        yield "", pump
    for pump, joint in itertools.product(parts, ["-", " ", ".", "=", ";"]):
        yield "", pump + joint
    for start, pump in itertools.product([*literals[:8], "a", "a-1", "a "], parts):
        yield start, pump


def _seconds(compiled: re.Pattern[str], start: str, pump: str, size: int, *, tries: int = 2) -> float:
    text = start + pump * (size // len(pump)) + "\x00"
    best = float("inf")
    for _ in range(tries):
        began = time.thread_time()  # not the clock: other work on this computer says nothing about a pattern
        compiled.sub("", text)
        best = min(best, time.thread_time() - began)
        if best < ENOUGH_S:
            break
    return best


def slow(pattern: str, flags: int = 0) -> str | None:
    """The first text ``pattern`` needs more than linear time for."""
    compiled = re.compile(pattern, flags)
    for start, pump in hostile(pattern, flags):
        small = _seconds(compiled, start, pump, SMALL)
        if small > 0.05:  # hopeless already: the large one would take minutes
            return f"{(start + pump * 3)!r}…: {small * 1000:.0f} ms for {SMALL} characters"
        large = _seconds(compiled, start, pump, LARGE)
        if large > ENOUGH_S and large > GROWTH * small:
            small, large = (_seconds(compiled, start, pump, size, tries=6) for size in (SMALL, LARGE))
        if large > ENOUGH_S and large > GROWTH * small:
            return f"{(start + pump * 3)!r}…: {small * 1000:.2f} ms for {SMALL}, {large * 1000:.1f} ms for {LARGE}"
    return None


FOUND = list(patterns())


@pytest.mark.parametrize(("where", "pattern", "flags"), FOUND, ids=[w for w, _, _ in FOUND])
def test_patterns_take_linear_time(where: str, pattern: str, flags: int) -> None:
    found = slow(pattern, flags)
    assert found is None, f"{where} takes more than linear time: {found}"


def test_the_check_sees_patterns_that_are_slow() -> None:
    assert len(FOUND) > 40, "the source was not read"
    assert slow(r"(?i)\b([\w\-]*(?:key|token)[\w\-]*)(\s*[:=]\s*)")  # what the redaction was
    assert slow(r"\s*;\s*domain\s*=")
    assert slow(r'(?s)<invoke\s+name="([^"]+)"\s*>(.*?)</invoke>')  # many openings, no end
    assert slow(r"^([a-z.]+?)-([0-9][a-z0-9-]*?)(-[^/]+)?\.whl$")
    assert slow(r"^[a-z0-9.]+$") is None
    assert sys.version_info >= (3, 11), "possessive quantifiers"
