"""The runner's delivery stage (brief 02 WS-G.4) and ``first_seq``, with fakes and real git in a local workspace."""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pydantic import SecretStr

from codefactory.agent import AgentWorkspace
from codefactory.agent.testing import Script
from codefactory.contracts import Delivery, GitHubRepoSource, TaskEventKind, TaskSpec, TaskStatus
from codefactory.core import Settings, new_id
from codefactory.repo import AUTHOR_EMAIL, GitToken, RepoSources, push_bundle, repo_source_for
from codefactory.runner.composition import default_repo_sources
from codefactory.runner.runner import continuing_note

from .fakes import Rig, make_rig


def gh_spec(**kw: object) -> TaskSpec:
    base: dict[str, object] = {
        "id": new_id(),
        "prompt": "Add a HELLO file",
        "repo": GitHubRepoSource(repository="acme/web", user_id="u-1", connection_id="c-1"),
        "profile": "test",
        "checks": ["test -f HELLO.md"],
        "delivery": Delivery(mode="pull_request"),
    }
    base.update(kw)
    return TaskSpec.model_validate(base)


async def write_hello(ws: AgentWorkspace) -> None:
    await ws.upload(b"hello\n", f"{ws.workdir}/HELLO.md")


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(  # noqa: S603
        ["git", *args],  # noqa: S607
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def stages(rig: Rig) -> list[str]:
    return [str(e.data["stage"]) for e in rig.sink.events if e.kind is TaskEventKind.status and "stage" in e.data]


async def test_succeeded_run_commits_and_bundles(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(act=write_hello), branch="main")
    spec = gh_spec()
    result = await rig.runner.run(spec, check_files={".cf-hidden/check.sh": "exit 0\n"})

    assert result.status is TaskStatus.succeeded, result.error
    d = result.delivery
    assert d is not None
    assert d.branch == f"codefactory/add-a-hello-file-{spec.id.replace('-', '')[:8]}"
    assert (d.base_branch, d.pushed, d.pr_url, d.bundle_artifact) == ("main", False, None, "delivery.bundle")
    project = rig.local()
    assert git(project, "rev-parse", f"{d.commit_sha}~1") == d.base_sha
    assert git(project, "show", "--name-only", "--format=", d.commit_sha).splitlines() == ["HELLO.md"]
    assert git(project, "log", "-1", "--format=%ae|%s", d.commit_sha) == f"{AUTHOR_EMAIL}|Add a HELLO file"

    bundle = rig.artifacts_root / spec.id / "delivery.bundle"
    assert bundle.read_bytes().startswith(b"# v")
    assert bundle.stat().st_mode & 0o077 == 0, "the bundle is private to its owner"
    heads = git(project, "bundle", "list-heads", str(bundle))
    assert heads == f"{d.commit_sha} refs/heads/{d.branch}"
    assert [s for s in stages(rig) if s in ("collecting", "committing", "committed")] == [
        "collecting",
        "committing",
        "committed",
    ]

    stored = (rig.artifacts_root / spec.id / "result.json").read_text()
    assert d.commit_sha in stored
    seqs = [e.seq for e in rig.sink.events]
    assert seqs == list(range(1, len(seqs) + 1))


async def test_a_task_begins_an_empty_repository(tmp_path: Path) -> None:
    """A repository that was just made on GitHub: from the clone to the pull request's branch (D-75)."""
    remote = tmp_path / "remote" / "acme" / "web.git"
    remote.parent.mkdir(parents=True)
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))

    class Tokens:
        async def repo_token(self, **_: object) -> GitToken:
            return GitToken(token=SecretStr("ghs_x"), expires_at=datetime.now(UTC) + timedelta(hours=1))

    script = Script(act=write_hello)
    rig = make_rig(tmp_path, script, repo_sources=RepoSources(Tokens(), git_url=f"file://{tmp_path}/remote"))
    result = await rig.runner.run(gh_spec())
    assert result.status is TaskStatus.succeeded, result.error
    assert "empty_repository" in stages(rig) and "what you write is its beginning" in rig.engine.sessions[0].prompts[0]
    made = result.delivery
    assert made is not None and made.base_branch == "main" and not made.updates_existing
    assert result.diff_stats is not None and result.diff_stats.files == ["HELLO.md"]
    pushed = await push_bundle(
        rig.artifacts_root / result.task_id / made.bundle_artifact, repository="acme/web", base_sha=made.base_sha,
        branch=made.branch, base_branch=made.base_branch, token=None, git_url=str(tmp_path / "remote"),
        expected_sha=made.commit_sha, expected_files=result.diff_stats.files,
    )  # fmt: skip
    assert git(remote, "rev-parse", f"{pushed.branch}^") == git(remote, "rev-parse", "main") == made.base_sha
    assert git(remote, "ls-tree", "--name-only", pushed.branch) == "HELLO.md" and git(remote, "ls-tree", "main") == ""


async def test_failed_checks_block_delivery(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(act=write_hello), branch="main")
    spec = gh_spec(checks=["false"])
    result = await rig.runner.run(spec)
    assert result.status is TaskStatus.failed
    assert result.error is not None and result.error.code == "checks_failed"
    assert result.delivery is None
    assert not (rig.artifacts_root / spec.id / "delivery.bundle").exists()


async def test_checks_may_be_optional_for_delivery(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(act=write_hello), branch="main")
    spec = gh_spec(checks=["false"], delivery=Delivery(mode="branch", require_checks_pass=False))
    result = await rig.runner.run(spec)
    assert result.status is TaskStatus.succeeded, result.error
    assert [c.passed for c in result.checks] == [False]
    assert result.delivery is not None


async def test_no_changes_means_no_delivery(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(), branch="main")
    result = await rig.runner.run(gh_spec())
    assert result.error is not None and result.error.code == "no_changes"
    assert result.delivery is None
    assert "committing" not in stages(rig)


async def test_custom_branch_and_message(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(act=write_hello), branch="main")
    spec = gh_spec(delivery=Delivery(mode="branch", branch="feature/hello", commit_message="Say hello\n\nBody."))
    result = await rig.runner.run(spec)
    assert result.delivery is not None and result.delivery.branch == "feature/hello"
    assert git(rig.local(), "log", "-1", "--format=%B", result.delivery.commit_sha) == "Say hello\n\nBody."


async def test_delivery_to_the_base_branch_goes_on_top_of_it(tmp_path: Path) -> None:
    """1.7.0: the user asked to push straight to main: the commit is made on top of main."""
    rig = make_rig(tmp_path, Script(act=write_hello), branch="main")
    result = await rig.runner.run(gh_spec(delivery=Delivery(mode="branch", branch="main")))
    assert result.status is TaskStatus.succeeded, result.error
    assert result.delivery is not None
    assert (result.delivery.branch, result.delivery.updates_existing) == ("main", True)


async def test_work_continues_on_an_existing_branch(tmp_path: Path) -> None:
    """1.7.0: the clone is the pull request's branch: the commit goes on top and the agent is told so."""
    rig = make_rig(tmp_path, Script(act=write_hello), branch="feature/pr")
    repo = GitHubRepoSource(repository="acme/web", user_id="u-1", connection_id="c-1", work_branch="feature/pr")
    result = await rig.runner.run(gh_spec(repo=repo, delivery=Delivery(mode="pull_request", branch="feature/pr")))
    assert result.status is TaskStatus.succeeded, result.error
    assert result.delivery is not None
    assert (result.delivery.branch, result.delivery.updates_existing) == ("feature/pr", True)
    assert "continuing" in stages(rig)
    assert continuing_note("feature/pr") in rig.engine.sessions[0].prompts[0]


async def merge_the_base(ws: AgentWorkspace) -> None:
    """What the agent does to resolve a pull request's conflicts: merge the base and leave it staged."""
    identity = "-c user.name=t -c user.email=t@t"  # a sandbox has one of its own
    merged = await ws.execute(f"git {identity} merge --no-commit origin/main")
    assert merged.exit_code == 0, merged.stderr


async def test_a_merge_of_the_base_branch_is_delivered_as_a_merge_commit(tmp_path: Path) -> None:
    """The pull request's base was fetched with it: the agent is told how to merge it, and its merge (left staged,
    MERGE_HEAD set) becomes a merge commit whose second parent is the base. Before, git refused the commit step's
    soft reset in the middle of a merge, and the base was not in the clone at all."""
    rig = make_rig(tmp_path, Script(act=merge_the_base), branch="feature/pr", base_branch="main")
    repo = GitHubRepoSource(
        repository="acme/web", user_id="u-1", connection_id="c-1", base_branch="main", work_branch="feature/pr"
    )
    spec = gh_spec(repo=repo, checks=["test -f BASE.md"], delivery=Delivery(mode="branch", branch="feature/pr"))
    result = await rig.runner.run(spec)

    assert result.status is TaskStatus.succeeded, result.error
    d = result.delivery
    assert d is not None and d.updates_existing
    project = rig.local()
    base_tip = git(project, "rev-parse", "refs/remotes/origin/main")
    assert git(project, "rev-list", "--parents", "-n", "1", d.commit_sha).split()[1:] == [d.base_sha, base_tip]
    assert set(git(project, "ls-tree", "--name-only", d.commit_sha).splitlines()) >= {"BASE.md", "PR.md"}
    prompt = rig.engine.sessions[0].prompts[0]
    assert continuing_note("feature/pr", "main") in prompt and "git merge --no-commit origin/main" in prompt
    bundle = rig.artifacts_root / spec.id / "delivery.bundle"
    header = bundle.read_bytes().split(b"\n\n", 1)[0].decode()
    assert f"-{d.base_sha}" in header and f"-{base_tip}" in header, "the base branch is a prerequisite, not sent"


async def test_without_a_merge_the_commit_has_one_parent(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(act=write_hello), branch="feature/pr", base_branch="main")
    repo = GitHubRepoSource(
        repository="acme/web", user_id="u-1", connection_id="c-1", base_branch="main", work_branch="feature/pr"
    )
    result = await rig.runner.run(gh_spec(repo=repo, delivery=Delivery(mode="branch", branch="feature/pr")))
    assert result.status is TaskStatus.succeeded, result.error
    d = result.delivery
    assert d is not None
    assert git(rig.local(), "rev-list", "--parents", "-n", "1", d.commit_sha).split()[1:] == [d.base_sha]


async def test_a_new_branch_is_not_marked_as_existing(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(act=write_hello), branch="main")
    repo = GitHubRepoSource(repository="acme/web", user_id="u-1", connection_id="c-1", work_branch="feature/new")
    result = await rig.runner.run(gh_spec(repo=repo, delivery=Delivery(mode="pull_request", branch="feature/new")))
    assert result.delivery is not None
    assert (result.delivery.branch, result.delivery.updates_existing) == ("feature/new", False)
    assert "continuing" not in stages(rig)


async def test_without_delivery_nothing_is_committed(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(act=write_hello), branch="main")
    result = await rig.runner.run(gh_spec(delivery=Delivery()))
    assert result.status is TaskStatus.succeeded
    assert result.delivery is None
    assert git(rig.local(), "log", "--format=%s") == "codefactory: baseline"


async def test_first_seq_continues_the_numbering(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(act=write_hello), branch="main")
    await rig.runner.run(gh_spec(), first_seq=42)
    seqs = [e.seq for e in rig.sink.events]
    assert seqs[0] == 42
    assert seqs == list(range(42, 42 + len(seqs)))


def test_composition_picks_repo_sources() -> None:
    assert default_repo_sources(Settings(_env_file=None)) is repo_source_for  # type: ignore[call-arg]
    configured = Settings(
        _env_file=None,  # type: ignore[call-arg]
        superfill_url="https://sf.test",
        internal_service_token=SecretStr("svc"),
        github_git_url="https://git.example",
    )
    sources = default_repo_sources(configured)
    assert isinstance(sources, RepoSources) and sources.git_url == "https://git.example"
