"""How large a run's result may be. It is stored with the task and read whole with every list the user opens, and what
is in it comes from a sandbox or from a user's own machine: fifty results of 2 MB filled the gateway's memory. A machine
sends it as one message, and one that is too large never arrived: the task ran five times, at full cost each time."""

from __future__ import annotations

from codefactory.contracts import CheckResult, ErrorInfo, RunResult, TaskStatus
from codefactory.core import storable_text
from codefactory.core.text import json_bytes

SUMMARY_CHARS = 20_000
CHECKS_MAX = 100
CHECK_COMMAND_CHARS = 2_000
CHECK_TAIL_CHARS = 2_000
ERROR_CHARS = 2_000
PLACE_CHARS = 320
FILES_BYTES = 400_000
"""All names of changed files together: about 6,000 files. The user reviews that list, so it is never cut: a change
with more is refused, as the runner refuses one it cannot list."""
TOO_LARGE = ErrorInfo(code="change_too_large", message="The change touches too many files to review.")


def fit_result(result: RunResult) -> RunResult:
    """``result`` with its texts cut to what is shown of them, and without characters that cannot be sent or stored.
    Unchanged when it is within the limits, as real ones are."""
    error = result.error
    if error is not None:
        error = ErrorInfo(code=_cut(error.code, 100), message=_cut(error.message, ERROR_CHARS))
    changes: dict[str, object] = {
        "summary": _cut(result.summary, SUMMARY_CHARS) if result.summary is not None else None,
        "checks": [_fit_check(check) for check in result.checks[:CHECKS_MAX]],
        "error": error,
        "metrics": result.metrics.model_copy(update={"model": _cut(result.metrics.model, 200)}),
    }
    stats = result.diff_stats
    if stats is not None and any(len(place) > PLACE_CHARS for place in stats.keys):
        stats = stats.model_copy(update={"keys": [_cut(place, PLACE_CHARS) for place in stats.keys]})
        changes["diff_stats"] = stats
    if stats is not None and len(json_bytes(stats.files)) > FILES_BYTES:
        changes |= {
            "diff_stats": stats.model_copy(update={"files": []}),
            "status": TaskStatus.failed if result.status is TaskStatus.succeeded else result.status,
            "error": error or TOO_LARGE,
            "delivery": None,
        }
    return result.model_copy(update=changes)


def _fit_check(check: CheckResult) -> CheckResult:
    tail = storable_text(check.output_tail[-CHECK_TAIL_CHARS:])
    return check.model_copy(update={"command": _cut(check.command, CHECK_COMMAND_CHARS), "output_tail": tail})


def _cut(text: str, limit: int) -> str:
    return storable_text(text if len(text) <= limit else text[: limit - 1] + "…")
