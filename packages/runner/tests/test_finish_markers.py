"""The agent's finish markers (QUESTION:, INCOMPLETE:) are found however the model decorates them.

Review of D-22: `text.upper().startswith("INCOMPLETE:")` missed `**INCOMPLETE:** npm test fails` and
`` `INCOMPLETE:` … `` (task.md itself shows the marker in backticks), so work the agent knew was broken was committed
and offered for push.
"""

from __future__ import annotations

import pytest

from codefactory.agent import AgentOutcome, OutcomeKind
from codefactory.runner.runner import INCOMPLETE, question_for_user, unfinished_by_agent


def finished(summary: str) -> AgentOutcome:
    return AgentOutcome(kind=OutcomeKind.finished, summary=summary, error=None, model="m")


MARKED = [
    "{m} npm test fails",
    "  {m} npm test fails",
    "{lower} npm test fails",
    "**{m}** npm test fails",
    "**{word}**: npm test fails",
    "`{m}` npm test fails",
    "## {m} npm test fails",
    "_{m}_ npm test fails",
    "{word} : npm test fails",
]


@pytest.mark.parametrize("shape", MARKED)
def test_incomplete_is_found_with_markdown_around_it(shape: str) -> None:
    text = shape.format(m="INCOMPLETE:", lower="incomplete:", word="INCOMPLETE")
    outcome = unfinished_by_agent(finished(text), expects_answer=False)
    assert outcome.error is not None and outcome.error.code == INCOMPLETE, text
    assert outcome.summary == "npm test fails"


@pytest.mark.parametrize("shape", MARKED)
def test_a_question_is_found_with_markdown_around_it(shape: str) -> None:
    text = shape.format(m="QUESTION:", lower="question:", word="QUESTION").replace("npm test fails", "Which colours?")
    assert question_for_user(finished(text)) == "Which colours?"


@pytest.mark.parametrize(
    "summary",
    [
        "Fixed the incomplete handling of refunds.",
        "Incomplete orders are now cancelled after a day.",
        "The QUESTION: field in the form is now required.",
        "Done. INCOMPLETE: nothing",
    ],
)
def test_ordinary_summaries_are_not_markers(summary: str) -> None:
    assert unfinished_by_agent(finished(summary), expects_answer=False).error is None
    assert question_for_user(finished(summary)) is None
