"""What a machine refuses from a server, whatever the server is (D-44): a compromised gateway must not reach the
user's files through a task."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from codefactory.contracts import AgentProfile, GitHubRepoSource, LocalRepoSource, ModelRef, TaskSpec
from codefactory.contracts.machines import ArtifactPut, CancelJob, Events, RunJob
from codefactory.machine.executor import refuse, remove_run_folder

TASK = "01a2be15-0846-72f1-9734-b0f3bbe01729"
PROFILE = AgentProfile(name="p", model=ModelRef(model="m"))


def spec(**over: Any) -> TaskSpec:
    base: dict[str, Any] = {
        "id": TASK,
        "prompt": "x",
        "repo": GitHubRepoSource(repository="acme/web", user_id="u", connection_id="c"),
    }
    return TaskSpec.model_validate(base | over)


@pytest.mark.parametrize("task_id", ["../..", "a/b", "..", "", "x" * 101, "a\\\\b", ".hidden"])
def test_path_like_task_ids_never_parse(task_id: str) -> None:
    with pytest.raises(ValidationError):
        CancelJob(task_id=task_id)
    with pytest.raises(ValidationError):
        Events(task_id=task_id, events=[])
    with pytest.raises(ValidationError):
        ArtifactPut(task_id=task_id, name="diff.patch", offset=0, data="")


def test_a_run_job_must_be_a_github_task_of_its_own_id() -> None:
    RunJob(task_id=TASK, first_seq=1, spec=spec(), profile=PROFILE)
    with pytest.raises(ValidationError, match="GitHub"):
        RunJob(task_id=TASK, first_seq=1, spec=spec(repo=LocalRepoSource(path="/Users/me/.ssh")), profile=PROFILE)
    with pytest.raises(ValidationError, match="hidden"):
        RunJob(task_id=TASK, first_seq=1, spec=spec(hidden_checks_dir="/Users/me"), profile=PROFILE)
    with pytest.raises(ValidationError, match="another task"):
        RunJob(task_id="other-task", first_seq=1, spec=spec(), profile=PROFILE)


def test_the_executor_refuses_the_same_even_if_a_message_skipped_validation() -> None:
    ok = RunJob(task_id=TASK, first_seq=1, spec=spec(), profile=PROFILE)
    assert refuse(ok) is None
    local = ok.model_copy(update={"spec": spec(repo=LocalRepoSource(path="/etc"))})
    assert refuse(local) is not None
    hidden = ok.model_copy(update={"spec": spec(hidden_checks_dir="/etc")})
    assert refuse(hidden) is not None
    traversal = ok.model_copy(update={"task_id": "../.."})
    assert refuse(traversal) is not None


def test_only_a_run_folder_inside_runs_is_removed(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    (runs / TASK).mkdir(parents=True)
    precious = tmp_path / "precious"
    precious.mkdir()
    (precious / "keep.txt").write_text("keep")
    remove_run_folder(runs, "../precious")
    assert (precious / "keep.txt").exists()
    (runs / "linked").symlink_to(precious)
    remove_run_folder(runs, "linked")
    assert (precious / "keep.txt").exists()
    remove_run_folder(runs, TASK)
    assert not (runs / TASK).exists()


def test_a_cli_login_is_used_only_when_the_machine_shares_it() -> None:
    from codefactory.contracts import NativeAgent

    native = AgentProfile(name="codex", model=ModelRef(model="gpt"), engine="native", native=NativeAgent(cli="codex"))
    job = RunJob(task_id=TASK, first_seq=1, spec=spec(), profile=native)
    refused = refuse(job)
    assert refused is not None and refused.code == "cli_login_not_shared"
    assert refuse(job, share_cli_logins=True) is None


def test_tasks_never_run_as_root(monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    from codefactory.core import ConfigError
    from codefactory.machine import runtime

    monkeypatch.delenv(runtime.AGENT_USER_ENV, raising=False)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    with pytest.raises(ConfigError, match="never run as root"):
        runtime.agent_user()
    monkeypatch.setenv(runtime.AGENT_USER_ENV, "root")
    with pytest.raises(ConfigError, match="never run as root"):
        runtime.agent_user()
    monkeypatch.setenv(runtime.AGENT_USER_ENV, "no-such-user-here")
    with pytest.raises(ConfigError, match="no user"):
        runtime.agent_user()
    monkeypatch.setattr(os, "geteuid", lambda: 501)
    with pytest.raises(ConfigError, match="only when codefactory runs as root"):
        runtime.agent_user()
    monkeypatch.delenv(runtime.AGENT_USER_ENV)
    assert runtime.agent_user() is None  # a normal user: tasks run as that user
