"""Reading a unified diff line by line, as git writes one."""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass

_HUNK = re.compile(r"@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


@dataclass(frozen=True, slots=True)
class AddedLine:
    index: int
    """Which of the diff's lines."""
    path: str
    number: int
    """Its line number in the new file; 0 when the diff does not say."""


def added_lines(lines: Sequence[str]) -> Iterator[AddedLine]:
    """The lines a diff adds. ``lines``: the diff, split at ``\\n`` and at nothing else (a file's line may hold a form
    feed). Told by the length each hunk says it has: an added line ``++ b/x`` looks like a file's header."""
    path, number, old, new = "", 0, 0, 0
    for index, line in enumerate(lines):
        if old <= 0 and new <= 0:
            if line.startswith("+++ "):
                path = diff_path(line[4:])
            elif found := _HUNK.match(line):
                old, number, new = (1 if n is None else int(n) for n in found.groups())
            elif line.startswith("+"):  # more than its hunk said: not from git, and an added line all the same
                yield AddedLine(index, path, 0)
        elif line.startswith("+"):
            yield AddedLine(index, path, number)
            number, new = number + 1, new - 1
        elif line.startswith("-"):
            old -= 1
        elif not line.startswith("\\"):  # "\ No newline at end of file" is no line of it
            number, old, new = number + 1, old - 1, new - 1


def diff_path(text: str) -> str:
    """The file that ``+++ b/src/x.ts`` names; quotes of git's own around it are taken off."""
    text = text.rstrip("\t\r")
    if len(text) > 1 and text[0] == text[-1] == '"':
        text = text[1:-1]
    return text.removeprefix("b/")
