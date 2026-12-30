"""Resuming a coding task from an earlier attempt's saved work (contracts 1.6.0): the patch step on real git
repositories, and the runner restoring the work and telling the agent about it."""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

import pytest

from codefactory.agent.testing import LocalAgentWorkspace, Script
from codefactory.contracts import LocalRepoSource, TaskEventKind, TaskSpec, TaskStatus
from codefactory.core import new_id
from codefactory.core.logging import redact_patch
from codefactory.runner.artifacts import LocalArtifactStore
from codefactory.runner.workspace_ops import RESUME_PATCH_NAME, apply_previous_work, collect_diff

from .fakes import make_rig


async def sh(ws: LocalAgentWorkspace, command: str) -> str:
    r = await ws.execute(command)
    assert r.exit_code == 0, (command, r.stdout, r.stderr)
    return r.stdout


@pytest.fixture
async def repo(tmp_path: Path) -> LocalAgentWorkspace:
    ws = LocalAgentWorkspace(tmp_path / "sandbox")
    lines = "".join(f"line {n}\n" for n in range(1, 11))
    await sh(
        ws,
        "git init -q && git config user.email t@t && git config user.name t && "
        f"printf '{lines}' > a.txt && printf 'keep\\n' > b.txt && git add -A && git commit -qm base",
    )
    return ws


async def head(ws: LocalAgentWorkspace) -> str:
    return (await sh(ws, "git rev-parse HEAD")).strip()


async def saved_patch(ws: LocalAgentWorkspace, change: str) -> str:
    """The diff an earlier attempt would have saved for ``change``; the checkout is clean again afterwards."""
    base = await head(ws)
    await sh(ws, change)
    patch = (await collect_diff(ws, base)).patch
    await sh(ws, "git reset -q --hard HEAD && git clean -fdq")
    return patch


async def test_saved_work_is_applied_new_and_changed_files(repo: LocalAgentWorkspace) -> None:
    patch = await saved_patch(
        repo, "mkdir -p app && printf 'x\\n' > app/page.tsx && sed -i.bak 's/line 2/LINE TWO/' a.txt && rm a.txt.bak"
    )
    applied = await apply_previous_work(repo, patch)
    assert applied is not None
    assert sorted(applied.files) == ["a.txt", "app/page.tsx"]
    assert applied.three_way is False
    assert "LINE TWO" in (repo.local_path("/workspace/project/a.txt")).read_text()
    assert not repo.local_path(f"/workspace/project/{RESUME_PATCH_NAME}").exists(), "the patch file is removed"


async def test_a_moved_base_is_merged_three_way(repo: LocalAgentWorkspace) -> None:
    patch = await saved_patch(repo, "sed -i.bak 's/line 2/LINE TWO/' a.txt && rm a.txt.bak")
    # Meanwhile the base changed right next to the saved change: a plain patch no longer fits, a 3-way merge does.
    await sh(repo, "sed -i.bak 's/line 4/line four/' a.txt && rm a.txt.bak && git commit -qam moved")
    applied = await apply_previous_work(repo, patch)
    assert applied is not None and applied.three_way is True
    text = repo.local_path("/workspace/project/a.txt").read_text()
    assert "LINE TWO" in text and "line four" in text


async def test_work_that_conflicts_is_kept_with_markers_for_the_agent(repo: LocalAgentWorkspace) -> None:
    """A redesign (36 files) was thrown away on resume because a rename pushed meanwhile changed some of the same
    lines: the 3-way merge left conflicts, and any conflict discarded everything. Now the merge is kept: what merged
    cleanly is in place, and the conflicting files carry markers for the agent to resolve."""
    patch = await saved_patch(
        repo,
        "mkdir -p app && printf 'new screen\\n' > app/home.tsx && sed -i.bak 's/line 2/OURS/' a.txt && rm a.txt.bak",
    )
    await sh(repo, "sed -i.bak 's/line 2/THEIRS/' a.txt && rm a.txt.bak && git commit -qam conflicting")
    applied = await apply_previous_work(repo, patch)
    assert applied is not None and applied.three_way is True
    assert applied.conflicts == ["a.txt"]
    assert sorted(applied.files) == ["a.txt", "app/home.tsx"]
    text = repo.local_path("/workspace/project/a.txt").read_text()
    assert "<<<<<<<" in text and "OURS" in text and "THEIRS" in text
    assert repo.local_path("/workspace/project/app/home.tsx").read_text() == "new screen\n"


async def test_a_patch_that_does_not_apply_at_all_leaves_a_clean_checkout(repo: LocalAgentWorkspace) -> None:
    patch = await saved_patch(repo, "sed -i.bak 's/line 2/OURS/' a.txt && rm a.txt.bak")
    await sh(repo, "git rm -q a.txt && git commit -qm removed")
    assert await apply_previous_work(repo, patch) is None
    assert (await sh(repo, "git status --porcelain")).strip() == ""


async def test_empty_or_truncated_work_is_not_applied(repo: LocalAgentWorkspace) -> None:
    assert await apply_previous_work(repo, "") is None
    patch = await saved_patch(repo, "printf 'x\\n' > new.txt")
    assert await apply_previous_work(repo, patch + "\n…[diff truncated]\n") is None
    assert (await sh(repo, "git status --porcelain")).strip() == ""


# ---------------------------------------------------------------------------------------------------- the runner

SAVED = """diff --git a/NOTES.md b/NOTES.md
new file mode 100644
--- /dev/null
+++ b/NOTES.md
@@ -0,0 +1 @@
+saved work
"""


async def write_hello(ws: object) -> None:
    await ws.upload(b"hello\n", f"{ws.workdir}/HELLO.md")  # type: ignore[attr-defined]


async def write_more(ws: object) -> None:
    await ws.upload(b"more\n", f"{ws.workdir}/MORE.md")  # type: ignore[attr-defined]


def task(**kw: object) -> TaskSpec:
    base: dict[str, object] = {
        "id": new_id(),
        "prompt": "Add HELLO.md",
        "repo": LocalRepoSource(path="/r"),
        "profile": "test",
    }
    base.update(kw)
    return TaskSpec.model_validate(base)


async def test_the_runner_restores_saved_work_and_tells_the_agent(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(act=write_hello, summary="Finished"))
    previous = new_id()
    await LocalArtifactStore(rig.artifacts_root).write_text(previous, "diff.patch", SAVED)
    result = await rig.runner.run(task(resume_from=previous))
    assert result.diff_stats is not None
    assert sorted(result.diff_stats.files) == ["HELLO.md", "NOTES.md"], "the change holds the saved work and the new"
    prompt = rig.engine.sessions[0].prompts[0]
    assert "Do not start over" in prompt and "NOTES.md" in prompt
    stages = [e.data.get("stage") for e in rig.sink.events if e.kind is TaskEventKind.status]
    assert "resuming" in stages and "resumed" in stages


async def test_a_resume_after_failed_checks_is_told_which_check_failed_and_why(tmp_path: Path) -> None:
    """Review finding: the resumed attempt only heard "stopped at a limit", never which check failed."""
    first = make_rig(tmp_path, Script(act=write_hello, summary="Finished"))
    failing = "sh -c 'echo src/a.ts: error TS2304 >&2; exit 2'"
    earlier = await first.runner.run(task(checks=["true", failing, "test -d .cf-hidden/never"]))
    assert earlier.error is not None and earlier.error.code == "checks_failed"

    (tmp_path / "again").mkdir()
    rig = make_rig(tmp_path / "again", Script(act=write_hello, summary="Finished"))  # a fresh sandbox
    shutil.copytree(first.artifacts_root / earlier.task_id, rig.artifacts_root / earlier.task_id)
    await rig.runner.run(task(resume_from=earlier.task_id))
    prompt = rig.engine.sessions[0].prompts[0]
    assert "Do not start over" in prompt
    assert "these checks failed" in prompt
    failed_part = prompt.split("these checks failed")[1]
    assert f"`{failing}` (exit 2)" in failed_part and "error TS2304" in failed_part
    assert "`true`" not in failed_part
    assert ".cf-hidden" not in prompt


async def test_a_task_that_was_interrupted_continues_from_its_own_work(tmp_path: Path) -> None:
    """A worker that restarted (a deploy), or a machine that lost its connection, started the task from nothing."""
    first = make_rig(tmp_path, Script(act=write_hello, summary="Finished", hang=True))
    spec = task()
    cancel = asyncio.Event()

    async def interrupted(ws: object) -> None:
        await write_hello(ws)
        cancel.set()

    first.engine.script.act = interrupted
    stopped = await first.runner.run(spec, cancel=cancel)
    assert stopped.status is TaskStatus.cancelled

    (tmp_path / "again").mkdir()
    rig = make_rig(tmp_path / "again", Script(act=write_more, summary="Finished"))
    shutil.copytree(first.artifacts_root / spec.id, rig.artifacts_root / spec.id)
    result = await rig.runner.run(spec, first_seq=9)
    assert result.diff_stats is not None and sorted(result.diff_stats.files) == ["HELLO.md", "MORE.md"]
    prompt = rig.engine.sessions[0].prompts[0]
    assert "interrupted from outside" in prompt and "Do not start over" in prompt and "HELLO.md" in prompt


async def test_the_work_of_an_interrupted_task_comes_before_the_attempt_it_resumed(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(act=write_hello, summary="Finished"))
    previous = new_id()
    spec = task(resume_from=previous)
    store = LocalArtifactStore(rig.artifacts_root)
    await store.write_text(previous, "diff.patch", SAVED)
    await store.write_text(spec.id, "diff.patch", SAVED.replace("saved work", "saved work and more"))
    await rig.runner.run(spec, first_seq=9)
    saved = (await store.read_bytes(spec.id, "diff.patch")).decode()
    assert "+saved work and more" in saved
    assert rig.engine.sessions[0].prompts[0].count("Do not start over") == 1


async def test_own_work_that_no_longer_fits_falls_back_to_the_resumed_attempt(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(act=write_hello, summary="Finished"))
    previous = new_id()
    spec = task(resume_from=previous)
    store = LocalArtifactStore(rig.artifacts_root)
    await store.write_text(previous, "diff.patch", SAVED)
    await store.write_text(spec.id, "diff.patch", "diff --git a/NOTES.md b/NOTES.md\ncut off")
    result = await rig.runner.run(spec, first_seq=9)
    assert result.diff_stats is not None and sorted(result.diff_stats.files) == ["HELLO.md", "NOTES.md"]


async def test_a_first_start_says_nothing_of_earlier_work(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(act=write_hello, summary="Finished"))
    await rig.runner.run(task(), first_seq=2)  # it was queued: that is an event too
    assert not {"resuming", "resume_skipped"} & {e.data.get("stage") for e in rig.sink.events}


async def test_without_usable_saved_work_the_task_starts_fresh(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, Script(act=write_hello, summary="Finished"))
    result = await rig.runner.run(task(resume_from=new_id()))  # nothing was saved under that id
    assert result.diff_stats is not None and result.diff_stats.files == ["HELLO.md"]
    assert "Do not start over" not in rig.engine.sessions[0].prompts[0]
    assert any(e.data.get("stage") == "resume_skipped" for e in rig.sink.events)


def test_a_question_cannot_be_resumed() -> None:
    with pytest.raises(ValueError, match="resume_from"):
        task(resume_from=new_id(), expect="answer")


async def test_saved_work_next_to_prose_about_tokens_still_applies(repo: LocalAgentWorkspace) -> None:
    """Review of D-21: the saved diff went through redact_tokens whole, so a context line such as "# the token
    returned by the API" became "# the token [REDACTED] by the API", `git apply` refused the patch and the resumed
    task silently started from scratch."""
    await sh(
        repo,
        "printf '# the token returned by the API is cached\\nCACHE = {}\\n' > auth.py && "
        "git add -A && git commit -qm auth",
    )
    patch = await saved_patch(repo, "sed -i.bak 's/^CACHE = {}/CACHE: dict = {}/' auth.py && rm auth.py.bak")
    applied = await apply_previous_work(repo, redact_patch(patch))
    assert applied is not None and applied.files == ["auth.py"]
    assert "CACHE: dict = {}" in repo.local_path("/workspace/project/auth.py").read_text()
