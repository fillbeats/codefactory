"""Code Factory git service: the RepoSource protocol, its sources, and delivery (brief §4.3, brief 02 WS-G).

``repo`` never imports ``agent``, ``sandbox`` or ``openhands``. It works on any ``SandboxFiles``; the runner passes the
agent's workspace.
"""

from codefactory.repo.base import CommandOutcome, GitToken, GitTokenProvider, RepoBaseline, RepoSource, SandboxFiles
from codefactory.repo.broker import SuperfillBroker
from codefactory.repo.delivery import (
    PushOutcome,
    bundle_change,
    commit_change,
    default_branch,
    default_commit_message,
    merged_parent,
    push_bundle,
)
from codefactory.repo.github import GitHubRepoSource, RepoSources
from codefactory.repo.github_api import GitHubApi
from codefactory.repo.gitutil import AUTHOR_EMAIL, AUTHOR_NAME
from codefactory.repo.local import BASELINE_MESSAGE, MAX_REPO_BYTES, LocalRepoSource, record_baseline, repo_source_for

__all__ = [
    "AUTHOR_EMAIL",
    "AUTHOR_NAME",
    "BASELINE_MESSAGE",
    "MAX_REPO_BYTES",
    "CommandOutcome",
    "GitHubApi",
    "GitHubRepoSource",
    "GitToken",
    "GitTokenProvider",
    "LocalRepoSource",
    "PushOutcome",
    "RepoBaseline",
    "RepoSource",
    "RepoSources",
    "SandboxFiles",
    "SuperfillBroker",
    "bundle_change",
    "commit_change",
    "default_branch",
    "default_commit_message",
    "merged_parent",
    "push_bundle",
    "record_baseline",
    "repo_source_for",
]
