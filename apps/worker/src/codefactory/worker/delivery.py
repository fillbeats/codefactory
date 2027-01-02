"""The deliver job: push the approved bundle and open the pull request (D-15, brief 02 §3 WS-G R-2).

Work that continued on an existing branch (contracts 1.7.0, D-18) goes on top of it; when that branch already has an
open pull request, the request carries the new commit and gets a comment saying what changed, instead of a new one."""

from __future__ import annotations

import re
import tempfile
from pathlib import Path

from codefactory.contracts import DeliveryResult, DiffStats, GitHubRepoSource, TaskEventKind, TaskRecord
from codefactory.core import RepoError, get_logger, mask_keys
from codefactory.repo import GitTokenProvider
from codefactory.repo.delivery import push_bundle
from codefactory.repo.github_api import GitHubApi
from codefactory.runner import ArtifactStore
from codefactory.worker.ports import Emit

log = get_logger(__name__)

PR_FOOTER = "Made by Code Factory from a request in Superfill. Review it like any other pull request."


_MENTION = re.compile(r"(?<![\w`/.@-])@(?=[A-Za-z0-9])")
# "Fixes #12" in a pull request closes the issue when it is merged; "#12" alone only links to it.
_CLOSING = re.compile(r"\b(close[sd]?|fix(?:e[sd])?|resolve[sd]?)(:?\s+)(?=(?:[\w.-]+/[\w.-]+)?#\d|https?://)", re.I)


def quoted(summary: str) -> list[str]:
    """The agent's words as a quote. They come from a model that read the repository and anything it links to, and
    are posted with the app's name: they mention nobody, close no issue, and stay inside the quote."""
    text = summary.strip()[:4000]
    text = _MENTION.sub("@\u200b", text)
    text = _CLOSING.sub(lambda m: f"{m[1]}\u200b{m[2]}", text)
    return [f"> {line}" for line in text.splitlines()]


def asked(record: TaskRecord) -> list[str]:
    """The user's request as a quote, without a key or password they gave the agent in it."""
    said = record.spec.delivery.public_note or record.spec.prompt
    return [f"> {line}" for line in mask_keys(said).strip().splitlines()[:40]]


def keys(stats: DiffStats) -> list[str]:
    lines: list[str] = []
    if stats.keys:
        places = ", ".join(f"`{place.replace('`', '')}`" for place in stats.keys)
        lines += [f"⚠️ **Seems to contain a key or password:** {places}. If it is real, replace it."]
    if stats.keys_unsearched:
        lines += ["⚠️ Not all of the change could be searched for keys and passwords."]
    return lines


def checks(record: TaskRecord) -> list[str]:
    """The checks with their commands, which may hold a key from the request too (``STRIPE_KEY=... npm test``)."""
    results = record.result.checks if record.result is not None else []
    if not results or record.spec.delivery.public_note:  # a command may name what must not be published
        return []
    said = record.spec.prompt
    commands = [" ".join(mask_keys(c.command, said_in=said).replace("`", "'").split()) for c in results]
    shown = [f"- {'✅' if c.passed else '❌'} `{command}`" for c, command in zip(results, commands, strict=True)]
    return ["### Checks", "", *shown]


def pull_request_body(record: TaskRecord) -> str:
    """Plain Markdown from what the run recorded. Agent text is quoted, never interpreted as instructions."""
    lines = ["### Task", "", *asked(record), ""]
    result = record.result
    if result is not None and result.summary and not record.spec.delivery.public_note:
        lines += ["### What the agent did", "", *quoted(mask_keys(result.summary, said_in=record.spec.prompt)), ""]
    if result is not None and result.diff_stats is not None:
        stats = result.diff_stats
        lines += [f"**Changes:** {stats.files_changed} file(s), +{stats.insertions} -{stats.deletions}", ""]
        lines += [*keys(stats), ""]
    lines += [*checks(record), ""]
    lines += ["---", f"{PR_FOOTER} Task `{record.id}`."]
    return "\n".join(lines)


def update_comment(record: TaskRecord, delivery: DeliveryResult) -> str:
    """The note left on a pull request that received a follow-up commit."""
    lines = [f"Code Factory pushed {delivery.commit_sha[:10]} to this pull request.", "", "### Task", ""]
    lines += asked(record)
    result = record.result
    if result is not None and result.summary and not record.spec.delivery.public_note:
        lines += ["", "### What changed", "", *quoted(mask_keys(result.summary, said_in=record.spec.prompt))]
    if result is not None and result.diff_stats is not None:
        lines += ["", *keys(result.diff_stats)]
    lines += ["", *checks(record)]
    if delivery.rebased_onto:
        lines += ["", f"The branch had new commits; the change was added on top of {delivery.rebased_onto[:10]}."]
    lines += ["", "---", f"{PR_FOOTER} Task `{record.id}`."]
    return "\n".join(lines)


class GitHubDeliverer:
    def __init__(
        self,
        *,
        tokens: GitTokenProvider,
        github: GitHubApi,
        artifacts: ArtifactStore,
        git_url: str = "https://github.com",
    ) -> None:
        self._tokens = tokens
        self._github = github
        self._artifacts = artifacts
        self._git_url = git_url

    async def deliver(self, record: TaskRecord, *, emit: Emit) -> DeliveryResult:
        delivery = record.delivery
        repo = record.spec.repo
        if delivery is None or not isinstance(repo, GitHubRepoSource):
            raise RepoError("delivery_missing", "There is no change to push.")
        try:
            bundle = await self._artifacts.read_bytes(record.id, delivery.bundle_artifact)
        except OSError as error:
            raise RepoError(
                "bundle_missing", "The prepared change is no longer available; run the task again."
            ) from error
        token = await self._tokens.repo_token(
            user_id=repo.user_id, connection_id=repo.connection_id, repository=repo.repository, access="push"
        )
        stats = record.result.diff_stats if record.result is not None else None
        with tempfile.TemporaryDirectory(prefix="cf-deliver-") as tmp:
            path = Path(tmp) / "change.bundle"
            path.write_bytes(bundle)
            outcome = await push_bundle(
                path,
                repository=repo.repository,
                base_sha=delivery.base_sha,
                branch=delivery.branch,
                token=token.token,
                git_url=self._git_url,
                expected_sha=delivery.commit_sha,  # exactly the commit the user approved (review finding 1)
                updates_existing=delivery.updates_existing,
                expected_files=stats.files if stats is not None else None,  # what the card said would change
                base_branch=delivery.base_branch,
            )
        branch = outcome.branch or delivery.branch
        pushed = delivery.model_copy(
            update={
                "pushed": True,
                "branch": branch,
                "commit_sha": outcome.commit_sha,
                "rebased_onto": outcome.rebased_onto,
            }
        )
        if outcome.rebased_onto:
            await emit(
                TaskEventKind.status,
                f"{branch} had new commits since the task started; the change was added on top of them",
                {"stage": "rebased", "onto": outcome.rebased_onto, "commit": outcome.commit_sha},
            )
        if branch != delivery.branch:
            await emit(
                TaskEventKind.status,
                f"The branch name {delivery.branch} was taken by other work; pushed as {branch}",
                {"stage": "renamed", "branch": branch},
            )
        note = "was already pushed" if outcome.already_there else "pushed"
        await emit(TaskEventKind.status, f"Branch {branch} {note}", {"stage": "pushed"})
        if record.spec.delivery.mode != "pull_request":
            return pushed

        existing = await self._github.open_pull_request_for(token.token, repo.repository, branch)
        if existing is not None:
            number, url = existing
            if not outcome.already_there:
                try:
                    await self._github.comment(token.token, repo.repository, number, update_comment(record, pushed))
                except RepoError as error:  # the commit is on the pull request; the note is a courtesy
                    log.warning("pull_request_comment_failed", number=number, code=error.code)
            await emit(TaskEventKind.status, f"Pull request #{number} updated", {"stage": "pull_request", "url": url})
            return pushed.model_copy(update={"pr_url": url, "pr_number": number, "pr_updated": True})

        # No pull request yet. A new branch targets the branch it started from; a branch the work continued on
        # targets the requested base, or the repository's default branch.
        target = delivery.base_branch
        if delivery.updates_existing:
            target = repo.base_branch or await self._github.default_branch(token.token, repo.repository)
        if target == branch:
            # Pushed straight to the target (the user asked for that): there is nothing to open a request for.
            return pushed
        note = record.spec.delivery.public_note
        title = mask_keys(
            record.spec.delivery.pr_title or (note.strip().splitlines()[0][:200] if note else record.title)
        )
        number, url = await self._github.create_pull_request(
            token.token,
            repo.repository,
            branch,
            target,
            title,
            pull_request_body(record),
            record.spec.delivery.draft,
        )
        await emit(TaskEventKind.status, f"Pull request #{number} opened", {"stage": "pull_request", "url": url})
        return pushed.model_copy(update={"pr_url": url, "pr_number": number})

    async def discard(self, record: TaskRecord) -> None:
        if record.delivery is not None:
            await self._artifacts.delete(record.id, record.delivery.bundle_artifact)
