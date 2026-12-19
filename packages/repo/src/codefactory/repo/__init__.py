"""Code Factory git service: the RepoSource protocol and its sources (brief §4.3).

``repo`` never imports ``agent``, ``sandbox`` or ``openhands``. It works on any ``SandboxFiles``; the runner passes the
agent's workspace.
"""

from codefactory.repo.base import CommandOutcome, GitToken, GitTokenProvider, RepoBaseline, RepoSource, SandboxFiles
from codefactory.repo.local import BASELINE_MESSAGE, MAX_REPO_BYTES, LocalRepoSource, record_baseline, repo_source_for

__all__ = [
    "BASELINE_MESSAGE",
    "MAX_REPO_BYTES",
    "CommandOutcome",
    "GitToken",
    "GitTokenProvider",
    "LocalRepoSource",
    "RepoBaseline",
    "RepoSource",
    "SandboxFiles",
    "record_baseline",
    "repo_source_for",
]
