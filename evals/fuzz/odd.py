# ruff: noqa: RUF001 - the odd characters are the point
"""Odd values, and ways to put them into a well-formed message."""

from __future__ import annotations

import copy
import json
import random
import sys
from typing import Any

sys.set_int_max_str_digits(0)

TEXTS = [
    "", " ", "\x00", "a\x00b", "\ud800", "x\udfff", "\u202eevil", "\r\n", "a\r\nX-Injected: 1", "null", "[]", "{}", "0",
    "-1", "²", "٣", "NaN", "é" * 300, "𝕏🎉", "\ufeff", "../../../../etc/passwd", "/etc/passwd", "..", ".", "/", "\\",
    "%00", "%2e%2e%2f", "%s%n%x", "{0.__class__}", "${7*7}", "{{7*7}}", "' OR '1'='1", '"; DROP TABLE tasks; --',
    "<script>alert(1)</script>", "$(id)", "`id`", "|id", "a" * 101, "a" * 9_000, "a" * 70_000, "key-" * 15_000,
    "a-" * 30_000, " " * 60_000, "=" * 50_000, "eyJ-" * 10_000, "\n" * 40_000, "((((" * 5_000, "github.com/a/b",
    "refs/heads/main", "--upload-pack=x", "-x", "main..x", "a.lock", "@{0}", "https://user:pw@h/", "file:///etc/passwd",
]  # fmt: skip
NUMBERS = [
    0, -1, 1, 2, 255, 2**15, 2**31 - 1, 2**31, 2**32, 2**53, 2**63 - 1, 2**63, 2**64, -(2**63), 10**400, 10**5000,
    0.5, -0.0, 1e308, 1e-320, float("nan"), float("inf"), float("-inf"),
]  # fmt: skip


sys.setrecursionlimit(10_000)  # for copying what is nested deep on purpose


def deep(levels: int, *, as_list: bool = True) -> Any:
    value: Any = 1
    for _ in range(levels):
        value = [value] if as_list else {"a": value}
    return value


class Odd:
    def __init__(self, rnd: random.Random, known: list[str]) -> None:
        self.rnd = rnd
        self.known = known
        """Ids that exist and belong to somebody else: the most interesting text of all."""

    def text(self) -> str:
        if self.known and self.rnd.random() < 0.25:
            return self.rnd.choice(self.known)
        return self.rnd.choice(TEXTS)

    def value(self) -> Any:
        pick = self.rnd.random()
        if pick < 0.5:
            return self.text()
        if pick < 0.75:
            return self.rnd.choice(NUMBERS)
        return self.rnd.choice(
            [None, True, False, [], {}, [None], {"": ""}, [[]], {"\x00": "\x00"}, {"__proto__": {"x": 1}}, deep(60),
             deep(300), deep(60, as_list=False), ["a"] * 3000, {str(i): i for i in range(2000)}, [self.text()] * 40]
        )  # fmt: skip

    def _places(self, value: Any, at: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
        out = [at]
        if isinstance(value, dict):
            for key, inner in value.items():
                out += self._places(inner, (*at, key))
        elif isinstance(value, list):
            for i, inner in enumerate(value[:20]):
                out += self._places(inner, (*at, i))
        return out

    def change(
        self, message: dict[str, Any], times: int | None = None, *, keep: tuple[str, ...] = ()
    ) -> dict[str, Any]:
        """``message`` with a few places changed; the top-level keys in ``keep`` stay as they are."""
        out = copy.deepcopy(message)
        for _ in range(times or self.rnd.choice([1, 1, 1, 2, 3, 6])):
            places = [p for p in self._places(out) if p and p[0] not in keep]
            if not places:
                break
            place = self.rnd.choice(places)
            holder: Any = out
            for key in place[:-1]:
                holder = holder[key]
            last, how = place[-1], self.rnd.random()
            old = holder[last]
            if how < 0.55:
                holder[last] = self.value()
            elif how < 0.65:
                del holder[last]
            elif how < 0.75:
                holder[last] = [old, old] if self.rnd.random() < 0.5 else {"value": old}
            elif how < 0.85 and isinstance(old, str):
                cut = self.rnd.randint(0, len(old))
                holder[last] = old[:cut] + self.rnd.choice(TEXTS[:40]) + old[cut:]
            elif how < 0.9 and isinstance(old, int):
                holder[last] = old + self.rnd.choice([-1, 1, 2**31])
            elif isinstance(holder, dict):
                holder[self.rnd.choice(["extra", "", "type", "id", "__class__", self.text()[:200]])] = self.value()
            else:
                holder.append(self.value())
        return out

    def written(self, message: Any, *, broken: float = 0.08) -> str:
        """``message`` as JSON text; now and then not quite JSON."""
        text = json.dumps(message, ensure_ascii=self.rnd.random() < 0.8 or "\\ud" in json.dumps(message))
        if self.rnd.random() >= broken:
            return text
        how = self.rnd.randrange(6)
        at = self.rnd.randint(0, len(text))
        if how == 0:
            return text[:at]
        if how == 1:
            return text[:at] + self.rnd.choice(["\x00", "\\", '"', "{", "]", "\\u12", ",,", "/*"]) + text[at:]
        if how == 2:
            return text + text
        if how == 3:
            return "[" * 100_000
        if how == 4:
            return '{"a":' * 50_000
        return text.replace('"', "'")
