"""The deliver job: push the approved bundle and open the pull request (D-15, brief 02 §3 WS-G R-2)."""

from __future__ import annotations

import tempfile
from pathlib import Path

from codefactory.contracts import DeliveryResult, GitHubRepoSource, TaskEventKind, TaskRecord
from codefactory.core import RepoError, get_logger
from codefactory.repo import GitTokenProvider
from codefactory.repo.delivery import push_bundle
from codefactory.repo.github_api import GitHubApi
from codefactory.runner import ArtifactStore
from codefactory.worker.ports import Emit

log = get_logger(__name__)

PR_FOOTER = "Made by Code Factory from a request in Superfill. Review it like any other pull request."


def pull_request_body(record: TaskRecord) -> str:
    """Plain Markdown from what the run recorded. Agent text is quoted, never interpreted as instructions."""
    lines = ["### Task", "", *(f"> {line}" for line in record.spec.prompt.strip().splitlines()[:40]), ""]
    result = record.result
    if result is not None and result.summary:
        lines += ["### What the agent did", "", result.summary.strip()[:4000], ""]
    if result is not None and result.diff_stats is not None:
        stats = result.diff_stats
        lines += [f"**Changes:** {stats.files_changed} file(s), +{stats.insertions} -{stats.deletions}", ""]
    if result is not None and result.checks:
        lines += ["### Checks", ""]
        lines += [f"- {'✅' if c.passed else '❌'} `{c.command}`" for c in result.checks]
        lines.append("")
    lines += ["---", f"{PR_FOOTER} Task `{record.id}`."]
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
            )
        note = "was already pushed" if outcome.already_there else "pushed"
        await emit(TaskEventKind.status, f"Branch {delivery.branch} {note}", {"stage": "pushed"})
        pushed = delivery.model_copy(update={"pushed": True})
        if record.spec.delivery.mode != "pull_request":
            return pushed
        title = record.spec.delivery.pr_title or record.title
        number, url = await self._github.create_pull_request(
            token.token,
            repo.repository,
            delivery.branch,
            delivery.base_branch,
            title,
            pull_request_body(record),
            record.spec.delivery.draft,
        )
        await emit(TaskEventKind.status, f"Pull request #{number} opened", {"stage": "pull_request", "url": url})
        return pushed.model_copy(update={"pr_url": url, "pr_number": number})

    async def discard(self, record: TaskRecord) -> None:
        if record.delivery is not None:
            await self._artifacts.delete(record.id, record.delivery.bundle_artifact)
