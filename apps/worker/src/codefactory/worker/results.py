"""How large a run's result may be. It is stored with the task and read whole with every list the user opens, and what
is in it comes from a sandbox or from a user's own machine: fifty results of 2 MB filled the gateway's memory."""

from __future__ import annotations

from codefactory.contracts import ErrorInfo, RunResult, TaskStatus

SUMMARY_CHARS = 20_000
CHECKS_MAX = 100
CHECK_COMMAND_CHARS = 2_000
CHECK_TAIL_CHARS = 2_000
ERROR_CHARS = 2_000
FILES_CHARS = 400_000
"""All names of changed files together: about 6,000 files. The user reviews that list, so it is never cut: a change
with more is refused, as the runner refuses one it cannot list."""
TOO_LARGE = ErrorInfo(code="change_too_large", message="The change touches too many files to review.")


def fit_result(result: RunResult) -> RunResult:
    """``result`` with its texts cut to what is shown of them. Unchanged when it is within the limits, as real ones
    are."""
    checks = [
        check.model_copy(
            update={
                "command": check.command[:CHECK_COMMAND_CHARS],
                "output_tail": check.output_tail[-CHECK_TAIL_CHARS:],
            }
        )
        for check in result.checks[:CHECKS_MAX]
    ]
    error = result.error
    if error is not None:
        error = ErrorInfo(code=error.code[:100], message=_cut(error.message, ERROR_CHARS))
    changes: dict[str, object] = {
        "summary": _cut(result.summary, SUMMARY_CHARS) if result.summary is not None else None,
        "checks": checks,
        "error": error,
        "metrics": result.metrics.model_copy(update={"model": result.metrics.model[:200]}),
    }
    stats = result.diff_stats
    if stats is not None and sum(len(name) + 4 for name in stats.files) > FILES_CHARS:
        changes |= {
            "diff_stats": stats.model_copy(update={"files": []}),
            "status": TaskStatus.failed if result.status is TaskStatus.succeeded else result.status,
            "error": error or TOO_LARGE,
            "delivery": None,
        }
    return result.model_copy(update=changes)


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"
