"""How a ``TaskRecord`` looks in Superfill: task cards, list cards, one-line summaries for the model, and ``data``.

Superfill renders every card string as plain text, keeps only https links and at most 20 list items
(``src/lib/tools/router/cards.ts``). Text that came from the agent or the user is untrusted: control and format
characters are removed and every string is cut to the card's limit here, before Superfill sees it.
"""

from __future__ import annotations

import unicodedata
from datetime import datetime
from typing import Any
from urllib.parse import quote, urlsplit

from codefactory.contracts import TaskRecord, TaskStatus
from codefactory.contracts.tools import (
    CARD_LIST_MAX_ITEMS,
    CardTaskStatus,
    ListCard,
    ListCardItem,
    LiveCard,
    TaskCard,
    TextCard,
)
from codefactory.core import mask_keys, printable

TITLE_MAX = 80
"""Task titles derived from the user's text (``create_task``)."""

CARD_STATUS: dict[TaskStatus, CardTaskStatus] = {
    TaskStatus.queued: "queued",
    TaskStatus.provisioning: "running",
    TaskStatus.preparing_repo: "running",
    TaskStatus.running_agent: "running",
    TaskStatus.checking: "running",
    TaskStatus.awaiting_approval: "running",
    TaskStatus.pushing: "running",
    TaskStatus.succeeded: "succeeded",
    TaskStatus.failed: "failed",
    TaskStatus.cancelled: "failed",
    TaskStatus.timed_out: "failed",
    TaskStatus.budget_exceeded: "failed",
}

STATUS_LABEL: dict[TaskStatus, str] = {
    TaskStatus.queued: "Queued",
    TaskStatus.provisioning: "Starting a sandbox",
    TaskStatus.preparing_repo: "Cloning the repository",
    TaskStatus.running_agent: "Agent working",
    TaskStatus.checking: "Running checks",
    TaskStatus.awaiting_approval: "Waiting for your approval",
    TaskStatus.pushing: "Pushing",
    TaskStatus.succeeded: "Done",
    TaskStatus.failed: "Failed",
    TaskStatus.cancelled: "Cancelled",
    TaskStatus.timed_out: "Timed out",
    TaskStatus.budget_exceeded: "Budget exceeded",
}

_RUNNING_DETAIL: dict[TaskStatus, str] = {
    TaskStatus.queued: "Waiting for a free worker.",
    TaskStatus.provisioning: "Starting a sandbox.",
    TaskStatus.preparing_repo: "Cloning the repository.",
    TaskStatus.running_agent: "The agent is working on the change.",
    TaskStatus.checking: "Running the checks.",
}

_FAILED_DEFAULT: dict[TaskStatus, str] = {
    TaskStatus.failed: "The task failed.",
    TaskStatus.cancelled: "The task was cancelled.",
    TaskStatus.timed_out: "The task ran out of time.",
    TaskStatus.budget_exceeded: "The task reached its cost limit.",
}


def clip(text: str, limit: int) -> str:
    """Plain, printable text of at most ``limit`` characters (an ellipsis marks a cut)."""
    clean = printable(text).strip()
    return clean if len(clean) <= limit else clean[: limit - 1].rstrip() + "…"


def title_from_task(task: str) -> str:
    """A short title from the user's request: its first non-empty line, whitespace collapsed, at most 80 characters."""
    task = mask_keys(task)  # the title names the pull request too
    first = next((line for line in task.splitlines() if line.strip()), task)
    return clip(" ".join(printable(first).split()), TITLE_MAX) or "Coding task"


def https_only(url: str | None) -> str | None:
    """``url`` if it is an absolute https URL, else None (Superfill drops every other link)."""
    if not url:
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    return url if parts.scheme == "https" and parts.netloc and len(url) <= 2000 else None


def repository(record: TaskRecord) -> str | None:
    return record.spec.repo.repository if record.spec.repo.kind == "github" else None


def task_url(record: TaskRecord, *, git_url: str) -> str | None:
    """The pull request, or the pushed branch on GitHub; None until something was pushed. https only."""
    delivery = record.delivery
    if delivery is None or not delivery.pushed:
        return None
    if delivery.pr_url:
        return https_only(delivery.pr_url)
    repo = repository(record)
    if repo is None:
        return None
    return https_only(f"{git_url.rstrip('/')}/{repo}/tree/{quote(delivery.branch, safe='/')}")


def _ready_state(record: TaskRecord) -> str:
    """``"3 files changed, checks passed"`` for a task waiting for approval."""
    result = record.result
    files = result.diff_stats.files_changed if result and result.diff_stats else None
    checks = result.checks if result else []
    if not checks:
        state = "no checks configured"
    elif all(check.passed for check in checks):
        state = "checks passed"
    else:
        state = "some checks failed"
    return state if files is None else f"{files} file{'s' if files != 1 else ''} changed, {state}"


FILES_SHOWN = 4
# What runs by itself once it is pushed, with the repository's secrets: worth a sentence of its own before approving.
_AUTOMATION = (".github/workflows/", ".github/actions/", ".gitlab-ci", ".circleci/", "Jenkinsfile", "azure-pipelines")


def shown_path(path: str) -> str:
    """A changed file's name as text on a card: the agent chose it, so nothing invisible or reordering stays in it
    (a right-to-left mark can make ``x.yml`` read as something else), and a long one keeps its end."""
    clean = "".join(ch for ch in path if ch.isprintable() and unicodedata.category(ch) != "Cf")
    return clean if len(clean) <= 60 else "…" + clean[-59:]


def _changed_files(record: TaskRecord) -> list[str]:
    result = record.result
    return list(result.diff_stats.files) if result is not None and result.diff_stats is not None else []


def automation_files(record: TaskRecord) -> list[str]:
    return [path for path in _changed_files(record) if path.lstrip('"').startswith(_AUTOMATION)]


def _review_note(record: TaskRecord) -> str:
    """The names of the changed files, those that run on push first: what the user approves, not only how much."""
    risky = automation_files(record)
    files = risky + [path for path in _changed_files(record) if path not in risky]
    if not files:
        return ""
    names = ", ".join(shown_path(path) for path in files[:FILES_SHOWN])
    more = f" and {len(files) - FILES_SHOWN} more" if len(files) > FILES_SHOWN else ""
    warning = " ⚠ Changes automation that runs on GitHub with the repository's secrets." if risky else ""
    return f" Files: {names}{more}.{warning}{keys_note(record)}"


def keys_note(record: TaskRecord) -> str:
    """Where the change seems to hold a key: in the diff it is masked, and once pushed it is no secret any more."""
    result = record.result
    stats = result.diff_stats if result is not None else None
    if stats is None:
        return ""
    places = stats.keys
    unsearched = " ⚠ Not all of it could be searched for keys and passwords." if stats.keys_unsearched else ""
    if not places:
        return unsearched
    names = ", ".join(shown_path(place) for place in places[:FILES_SHOWN])
    more = f" and {len(places) - FILES_SHOWN} more" if len(places) > FILES_SHOWN else ""
    return (
        f" ⚠ Seems to contain a key or password: {names}{more}. Everyone who can read the repository will see it."
        + unsearched
    )


def _push_plan(record: TaskRecord) -> str:
    """What approving does on GitHub, in one phrase (contracts 1.7.0: existing branches get a commit on top)."""
    delivery = record.delivery
    if delivery is not None and delivery.updates_existing:
        return f"adds the commit on top of {delivery.branch} (its open pull request, if any, updates)"
    branch = f" {delivery.branch}" if delivery is not None else ""
    if record.spec.delivery.mode == "pull_request":
        return f"pushes the new branch{branch} and opens a pull request"
    return f"pushes the new branch{branch}"


def _pushing_detail(record: TaskRecord) -> str:
    delivery = record.delivery
    if delivery is not None and delivery.updates_existing:
        return f"Approved. Adding the commit on top of {delivery.branch}."
    if record.spec.delivery.mode == "pull_request":
        return "Approved. Pushing the branch and opening the pull request."
    return "Approved. Pushing the branch."


def _succeeded_detail(record: TaskRecord) -> str:
    delivery = record.delivery
    if delivery and delivery.pushed:
        moved = " The branch had new commits; the change went on top of them." if delivery.rebased_onto else ""
        if delivery.pr_updated:
            ref = f"#{delivery.pr_number}" if delivery.pr_number is not None else ""
            return f"Pull request {ref} updated: new commit on {delivery.branch}.".replace("  ", " ") + moved
        if delivery.pr_number is not None:
            return f"Pull request #{delivery.pr_number} opened from {delivery.branch}." + moved
        if delivery.pr_url:
            return f"Pull request opened from {delivery.branch}." + moved
        if delivery.updates_existing:
            return f"Commit pushed on top of {delivery.branch}." + moved
        return f"Branch {delivery.branch} pushed." + moved
    summary = record.result.summary if record.result else None
    return summary or "The task finished."


NEEDS_INPUT = "needs_input"  # the runner's error code when the agent asks the user a question (QUESTION:)


def needs_input(record: TaskRecord) -> str | None:
    """The agent's question when the task stopped to ask the user something, else None."""
    if record.error is not None and record.error.code == NEEDS_INPUT and record.status.is_terminal:
        return record.error.message
    return None


def failure_message(record: TaskRecord) -> str:
    return record.error.message if record.error else _FAILED_DEFAULT.get(record.status, "The task did not succeed.")


def saved_work(record: TaskRecord) -> tuple[int, int] | None:
    """(files, added lines) of the work a coding task saved before it stopped early; None when there is none.
    Such a task can be resumed from that work (resume_task, contracts 1.6.0)."""
    status = record.status
    if not status.is_terminal or status is TaskStatus.succeeded or record.spec.expect == "answer":
        return None
    stats = record.result.diff_stats if record.result else None
    if stats is None or stats.files_changed == 0:
        return None
    return stats.files_changed, stats.insertions


def resumable(record: TaskRecord) -> bool:
    """A coding task that stopped early on a GitHub repository can be tried again (from its saved work if any)."""
    status = record.status
    return (
        status.is_terminal
        and status is not TaskStatus.succeeded
        and record.spec.expect != "answer"
        and record.spec.repo.kind == "github"
        and needs_input(record) is None  # running the same request again cannot answer the question
    )


def _saved_note(record: TaskRecord) -> str:
    saved = saved_work(record)
    return f" Work saved: {saved[0]} file(s), +{saved[1]} lines; it can continue from there." if saved else ""


def detail(record: TaskRecord) -> str:
    status = record.status
    question = needs_input(record)
    if question is not None:
        text = f"Needs your answer: {question} Reply in the chat and the work continues with your answer."
    elif status.is_terminal:
        text = (
            _succeeded_detail(record)
            if status is TaskStatus.succeeded
            else failure_message(record) + _saved_note(record)
        )
    elif record.cancel_requested:
        text = "Cancelling…"
    elif status is TaskStatus.awaiting_approval:
        text = (
            f"Ready: {_ready_state(record)}.{_review_note(record)} Approving {_push_plan(record)}. "
            "Say 'approve' to push."
        )
    elif status is TaskStatus.pushing:
        text = _pushing_detail(record)
    elif status is TaskStatus.running_agent and record.spec.expect == "answer":
        text = "The agent is reading the code. The answer appears here when it is done."
    else:
        text = _RUNNING_DETAIL.get(status, STATUS_LABEL[status])
    return clip(text, 1000)


def previews(record: TaskRecord) -> list[str]:
    """The task's screenshots of the UI it built (1.8.0), by name."""
    return list(record.result.previews) if record.result else []


def live_card(record: TaskRecord, *, template: str | None, now: datetime) -> LiveCard | None:
    """The app the agent left running (1.9.0), while it is live: its link (Settings.live_url_template with the
    token), title and port. Nothing once it stopped or expired, or when live links are not configured."""
    live = record.live
    if template is None or live is None or not live.active(now):
        return None
    return LiveCard(
        url=template.format(token=live.token),
        title=clip(printable(live.app.title), 80) or "App",
        port=live.app.port,
        expires_at=min(live.expires_at, live.ends_at).isoformat(),
    )


def local_app_card(record: TaskRecord, *, machine: str, now: datetime) -> LiveCard | None:
    """The app the agent left running on the user's own machine (1.11.0): its link opens only on that computer. Only
    for a machine that is connected: the app ends with the ``codefactory`` command there."""
    app = record.result.local_app if record.result is not None else None
    if app is None or now >= app.ends_at or record.status is TaskStatus.cancelled:
        return None
    return LiveCard(
        url=app.url,
        title=clip(printable(app.title), 80) or "App",
        port=app.port,
        expires_at=app.ends_at.isoformat(),
        machine=machine[:64],
    )


def task_card(record: TaskRecord, *, git_url: str, live: LiveCard | None = None) -> TaskCard:
    return TaskCard(
        title=clip(record.title, 200) or "Coding task",
        status=CARD_STATUS[record.status],
        url=task_url(record, git_url=git_url),
        detail=detail(record),
        previews=previews(record),
        # Approve from the card itself (Superfill still asks the user to confirm); no chat round trip needed.
        actions=["approve"] if record.status is TaskStatus.awaiting_approval else [],
        live=live,
    )


ANSWER_CARD_MAX = 4000

# Read by the chat model with a finished answer (Superfill does not show the summary of an answer card).
ANSWER_GUIDANCE = (
    "The agent's full report is in data.answer. Answer the user's question from it in your own words: lead with what "
    "they asked, keep the useful file paths, and do not paste the whole report (the user can open it on the card)."
)


def answer(record: TaskRecord) -> str | None:
    """The agent's answer of a finished question task (``expect == "answer"``), as plain printable text."""
    if record.spec.expect != "answer" or record.status is not TaskStatus.succeeded or record.result is None:
        return None
    text = printable(record.result.summary or "").strip()
    return text or None


def card(record: TaskRecord, *, git_url: str, live: LiveCard | None = None) -> TaskCard | TextCard:
    """The card for a task: a finished question shows its answer as text; everything else is a task card."""
    text = answer(record)
    if text is not None and live is not None:
        # run_app (1.9.0): the link is the result; the agent's notes on how to use the app go with it.
        return task_card(record, git_url=git_url, live=live).model_copy(update={"detail": clip(text, 1000)})
    if text is not None:
        return TextCard(title=clip(record.title, 200) or "Code explanation", body=clip(text, ANSWER_CARD_MAX))
    return task_card(record, git_url=git_url, live=live)


def summary(record: TaskRecord, *, git_url: str) -> str:
    """One or two plain sentences, shown on the card and read by Superfill's model. The task id is in the data."""
    where = f" on {repository(record)}" if repository(record) else ""
    head = f'"{clip(record.title, 120)}"{where}'
    status = record.status
    url = task_url(record, git_url=git_url)
    if status is TaskStatus.queued:
        text = f"{head} is queued and starts when a worker is free."
    elif status is TaskStatus.awaiting_approval:
        text = (
            f"{head} is ready for review ({_ready_state(record)}). Approving {_push_plan(record)}. "
            "Nothing is pushed until the user approves; call approve_task only after they agree."
            + (
                " It changes automation that runs on GitHub with the repository's secrets: tell the user."
                if automation_files(record)
                else ""
            )
            + (f"{keys_note(record)} Tell the user before they approve." if keys_note(record) else "")
        )
    elif record.cancel_requested and not status.is_terminal:
        text = f"{head} is being cancelled."
    elif status is TaskStatus.pushing:
        text = f"{head} was approved and is being pushed."
    elif not status.is_terminal:
        text = f"{head} is running: {STATUS_LABEL[status].lower()}."
    elif needs_input(record) is not None:
        text = (
            f"{head} needs the user's answer before it can go on. The agent asks: {needs_input(record)} Ask the user "
            "this question. When they answer, call create_task again with the original task plus their answer (same "
            "repository and branch); do not call resume_task."
        )
    elif status is TaskStatus.succeeded and answer(record) is not None:
        text = f"{head} finished. {ANSWER_GUIDANCE}"
    elif status is TaskStatus.succeeded:
        merge_note = (
            " Code Factory opened it but does not merge it: it stays open until someone merges it (GitHub's "
            "merge_pull_request tool, after the user confirms, or on GitHub)."
            if record.delivery and record.delivery.pr_url
            else ""
        )
        text = f"{head} succeeded. {detail(record)}" + (f" Link: {url}." if url else "") + merge_note
    else:
        saved = saved_work(record)
        retry = (
            f" Its work so far ({saved[0]} file(s), +{saved[1]} lines) was saved: if the user wants to retry or "
            "continue, call resume_task with this task_id (it continues from that work); do not use create_task."
            if saved
            else (" If the user wants to retry, call resume_task with this task_id." if resumable(record) else "")
        )
        text = (
            f"{head} ended ({STATUS_LABEL[status].lower()}): {failure_message(record)}{retry} "
            "Tell the user; do not start it again unless they ask."
        )
    shots = previews(record)
    if shots and (status.is_terminal or status is TaskStatus.awaiting_approval):
        # Asked for "a screenshot of the dashboard", the model answered it could not show images (2026-12-25).
        text += (
            f" Its card shows {len(shots)} screenshot(s) of the UI the agent built ({', '.join(shots[:8])}). When the "
            "user asks to see the app or a screenshot, call get_task with this task_id: its card shows them."
        )
    return clip(text, 2000)


def task_data(record: TaskRecord, *, git_url: str, live: LiveCard | None = None) -> dict[str, Any]:
    """The machine-readable part of a tool result: small, no secrets, no connection ids."""
    result = record.result
    data: dict[str, Any] = {
        "task_id": record.id,
        "title": record.title,
        "status": record.status.value,
        "card_status": CARD_STATUS[record.status],
        "repository": repository(record),
        "created_at": record.created_at.isoformat(),
        "updated_at": record.updated_at.isoformat(),
        "cancel_requested": record.cancel_requested,
        "url": task_url(record, git_url=git_url),
    }
    data["kind"] = "question" if record.spec.expect == "answer" else "change"
    if resumable(record):
        saved = saved_work(record)
        data["resumable"] = True
        if saved:
            data["saved_work"] = {"files": saved[0], "insertions": saved[1]}
    if record.spec.resume_from:
        data["resumed_from"] = record.spec.resume_from
    question = needs_input(record)
    if question is not None:
        data["needs_input"] = question
    text = answer(record)
    if text is not None:
        data["answer"] = clip(text, 20_000)
    if result and result.diff_stats and record.spec.expect != "answer":
        data["files_changed"] = result.diff_stats.files_changed
    if previews(record):
        # The user sees these screenshots on the card; the model only needs to know they are there.
        data["previews"] = previews(record)
    if live is not None:
        # The model can tell the user it is there (the card has an Open button) and until when.
        data["live"] = live.model_dump(mode="json")
    if record.delivery:
        data["branch"] = record.delivery.branch
        data["pr_number"] = record.delivery.pr_number
        data["updates_existing_branch"] = record.delivery.updates_existing
        if record.delivery.pr_updated:
            data["pr_updated"] = True
    if record.error:
        data["error"] = {"code": record.error.code, "message": record.error.message}
    return data


def list_card(records: list[TaskRecord], *, repository_filter: str | None, git_url: str) -> ListCard:
    items = [
        ListCardItem(
            title=clip(record.title, 300) or "Coding task",
            subtitle=clip(" · ".join(filter(None, [repository(record), STATUS_LABEL[record.status]])), 300),
            url=task_url(record, git_url=git_url),
            badge=CARD_STATUS[record.status],
        )
        for record in records[:CARD_LIST_MAX_ITEMS]
    ]
    title = f"Code Factory tasks on {repository_filter}" if repository_filter else "Code Factory tasks"
    return ListCard(title=clip(title, 200), items=items)


def list_summary(records: list[TaskRecord], *, repository_filter: str | None) -> str:
    where = f" on {repository_filter}" if repository_filter else ""
    if not records:
        return f"The user has no Code Factory tasks{where}."
    lines = "; ".join(f'{r.id} "{clip(r.title, 60)}" ({STATUS_LABEL[r.status].lower()})' for r in records)
    return clip(f"{len(records)} most recent task{'s' if len(records) != 1 else ''}{where}: {lines}.", 2000)
