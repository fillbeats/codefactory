"""The CLI's output layer: the only place in Code Factory that prints.

Results go to stdout; progress, notices and errors go to stderr, so ``--json`` output stays machine-readable.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from typing import TextIO

import typer

from codefactory.contracts import RunResult, TaskStatus
from codefactory.core import printable

DIFF_PREVIEW_LINES = 400

_STATUS_COLOURS = {
    TaskStatus.succeeded: typer.colors.GREEN,
    TaskStatus.failed: typer.colors.RED,
    TaskStatus.cancelled: typer.colors.YELLOW,
    TaskStatus.timed_out: typer.colors.YELLOW,
    TaskStatus.budget_exceeded: typer.colors.YELLOW,
}


class Output:
    def __init__(self, out: TextIO | None = None, err: TextIO | None = None, *, colour: bool | None = None) -> None:
        self._out = out or sys.stdout
        self._err = err or sys.stderr
        self._colour = self._err.isatty() if colour is None else colour

    def style(self, text: str, colour: str | None = None, *, bold: bool = False, dim: bool = False) -> str:
        if not self._colour:
            return text
        return typer.style(text, fg=colour, bold=bold, dim=dim)

    def line(self, text: str = "") -> None:
        """A line of the command's result, on stdout."""
        print(text, file=self._out, flush=True)

    def notice(self, text: str) -> None:
        """Progress or a hint, on stderr."""
        print(text, file=self._err, flush=True)

    def error(self, text: str) -> None:
        print(self.style("error: ", typer.colors.RED, bold=True) + text, file=self._err, flush=True)

    def table(self, headers: Sequence[str], rows: Sequence[Sequence[str]]) -> None:
        widths = [len(h) for h in headers]
        for row in rows:
            widths = [max(w, len(cell)) for w, cell in zip(widths, row, strict=True)]
        self.line(self.style("  ".join(h.ljust(w) for h, w in zip(headers, widths, strict=True)).rstrip(), bold=True))
        for row in rows:
            self.line("  ".join(cell.ljust(w) for cell, w in zip(row, widths, strict=True)).rstrip())

    def run_result(self, result: RunResult, diff_text: str | None) -> None:
        """The human summary printed after ``cf run``."""
        status = self.style(result.status.value, _STATUS_COLOURS.get(result.status), bold=True)
        self.line()
        error = f" ({result.error.code}: {printable(result.error.message)})" if result.error else ""
        self.line(f"Result: {status}{error}")
        if result.summary:
            self.line()
            self.line("Agent summary:")
            for text in printable(result.summary).strip().splitlines():
                self.line(f"  {text}")
        if result.diff_stats is not None:
            stats = result.diff_stats
            self.line()
            self.line(
                f"Changes: {stats.files_changed} file(s), "
                + self.style(f"+{stats.insertions}", typer.colors.GREEN)
                + " "
                + self.style(f"-{stats.deletions}", typer.colors.RED)
            )
            for path in stats.files:
                self.line(f"  {printable(path)}")
        if result.checks:
            self.line()
            self.line("Checks:")
            for check in result.checks:
                mark = self.style("pass", typer.colors.GREEN) if check.passed else self.style("FAIL", typer.colors.RED)
                why = " (timed out)" if check.timed_out else f" (exit {check.exit_code})" if not check.passed else ""
                self.line(f"  {mark}  {printable(check.command)}  {check.duration_s:.1f}s{why}")
        if diff_text:
            self.line()
            self.line("Diff:")
            lines = printable(diff_text).splitlines()
            for text in lines[:DIFF_PREVIEW_LINES]:
                self.line(self._diff_line(text))
            if len(lines) > DIFF_PREVIEW_LINES:
                self.line(self.style(f"… {len(lines) - DIFF_PREVIEW_LINES} more lines in diff.patch", dim=True))
        m = result.metrics
        self.line()
        cost = f"${m.cost_usd:.4f}" if m.cost_usd is not None else "cost unknown"
        tokens = (
            f"{m.prompt_tokens:,} in / {m.completion_tokens:,} out tokens"
            if m.prompt_tokens is not None and m.completion_tokens is not None
            else "tokens unknown"
        )
        steps = f"{m.iterations} steps" if m.iterations is not None else "steps unknown"
        self.line(f"Model {m.model} · {m.duration_s:.0f}s total, {m.agent_duration_s:.0f}s agent · {steps} · {tokens}")
        self.line(f"{cost} · artifacts: {result.artifacts_path}")

    def _diff_line(self, text: str) -> str:
        if text.startswith(("+++", "---")):
            return self.style(text, bold=True)
        if text.startswith("+"):
            return self.style(text, typer.colors.GREEN)
        if text.startswith("-"):
            return self.style(text, typer.colors.RED)
        if text.startswith("@@"):
            return self.style(text, typer.colors.CYAN)
        return text
