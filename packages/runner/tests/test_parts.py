from __future__ import annotations

import io
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from codefactory.agent.testing import LocalAgentWorkspace
from codefactory.contracts import TaskEvent, TaskEventKind
from codefactory.core import ConfigError, RepoError
from codefactory.runner import ConsoleSink, LocalArtifactStore, ProfileStore
from codefactory.runner.workspace_ops import (
    apply_previous_work,
    collect_diff,
    exclude_build_output,
    missing_parts,
    run_check,
)

REPO_PROFILES = Path(__file__).resolve().parents[3] / "profiles"


# ------------------------------------------------------------------------------------------------ profiles


def test_repository_profiles_are_valid() -> None:
    store = ProfileStore(REPO_PROFILES)
    assert "default" in store.names()
    for profile in store.all():
        assert profile.limits.max_wall_seconds > 0


def test_profiles_on_the_acp_bridge_do_not_condense() -> None:
    """The ACP bridge keeps one model session per conversation and sends it only the new messages, and the ACP agent
    compacts its own context. A condensed history matches no session, so the bridge starts a new one and replays the
    summary: in the coding evals, every task past 30 events (6 of 58) paid 30-44% of its cache writes for this and
    lost its working memory mid-task (D-34)."""
    store = ProfileStore(REPO_PROFILES)
    bridges = ("CF_ACP_BRIDGE_URL", "CF_OPENCODE_BRIDGE_URL", "CF_CODEX_BRIDGE_URL", "CF_ANTIGRAVITY_BRIDGE_URL")
    on_bridge = [p for p in store.all() if p.model.base_url_env in bridges]
    assert {p.name for p in on_bridge} == {
        "claude-acp",
        "claude-acp-fast",
        "opencode-acp",
        "codex-acp",
        "antigravity-acp",
    }
    for profile in on_bridge:
        assert profile.condenser is False, profile.name


def test_unknown_profile_lists_the_available_ones(tmp_path: Path) -> None:
    (tmp_path / "a.yaml").write_text("name: a\nmodel:\n  model: m\n")
    with pytest.raises(ConfigError, match="Available: a"):
        ProfileStore(tmp_path).get("b")


@pytest.mark.parametrize(
    ("text", "match"),
    [
        ("name: x\n", "model"),
        ("- a list\n", "mapping"),
        ("name: other\nmodel:\n  model: m\n", "must be 'x'"),
        ("name: x\nmodel: {model: m}\nsurprise: 1\n", "surprise"),
        (": : :\n", "YAML"),
    ],
)
def test_invalid_profiles(tmp_path: Path, text: str, match: str) -> None:
    (tmp_path / "x.yaml").write_text(text)
    with pytest.raises(ConfigError, match=match):
        ProfileStore(tmp_path).get("x")


def test_profile_names_cannot_be_paths(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        ProfileStore(tmp_path).get("../etc/passwd")


# ------------------------------------------------------------------------------------------------ artifacts


async def test_artifact_paths_stay_inside_the_task_directory(tmp_path: Path) -> None:
    store = LocalArtifactStore(tmp_path)
    await store.write_text("t1", "checks/1.log", "ok")
    assert (tmp_path / "t1" / "checks" / "1.log").read_text() == "ok"
    with pytest.raises(ValueError, match="escapes"):
        await store.write_text("t1", "../t2/x", "no")
    with pytest.raises(ValueError, match="invalid task id"):
        store.location("../x")


async def test_a_part_of_an_artifact_is_read_on_its_own(tmp_path: Path) -> None:
    store = LocalArtifactStore(tmp_path)
    await store.write_bytes("t", "diff.patch", b"0123456789")
    assert await store.read_part("t", "diff.patch", offset=0, size=4) == (b"0123", 10)
    assert await store.read_part("t", "diff.patch", offset=8, size=4) == (b"89", 10)
    assert await store.read_part("t", "diff.patch", offset=99, size=4) == (b"", 10)
    assert await store.exists("t", "diff.patch")
    for name in ("missing", "", "../other/diff.patch", "a\0b", "x" * 5000):
        assert not await store.exists("t", name)


async def test_artifacts_are_redacted(tmp_path: Path) -> None:
    store = LocalArtifactStore(tmp_path)
    token = "ghp_" + "c" * 36
    await store.write_text("t", "a.log", f"token {token}")
    await store.write_json("t", "b.json", {"api_key": "plain-secret", "n": 3})
    assert token not in (tmp_path / "t" / "a.log").read_text()
    text = (tmp_path / "t" / "b.json").read_text()
    assert "plain-secret" not in text and '"n": 3' in text


# ------------------------------------------------------------------------------------------------ console


async def test_console_sink_hides_other_unless_verbose_and_shows_the_readers_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def event(kind: TaskEventKind) -> TaskEvent:
        return TaskEvent(task_id="t", seq=1, at=datetime(2026, 1, 1, 12, 0, tzinfo=UTC), kind=kind, summary="hi")

    out = io.StringIO()
    sink = ConsoleSink(out, colour=False)
    monkeypatch.setenv("TZ", "Asia/Kolkata")
    time.tzset()
    try:
        await sink.emit(event(TaskEventKind.command))
        await sink.emit(event(TaskEventKind.other))
    finally:
        monkeypatch.undo()
        time.tzset()
    assert out.getvalue() == "17:30:00      $ hi\n"
    verbose = io.StringIO()
    await ConsoleSink(verbose, colour=False, verbose=True).emit(event(TaskEventKind.other))
    assert "hi" in verbose.getvalue()


# ------------------------------------------------------------------------------------------------ diff and checks


async def _repo(tmp_path: Path) -> tuple[LocalAgentWorkspace, str]:
    ws = LocalAgentWorkspace(tmp_path)
    r = await ws.execute(
        "git init -q && echo a > a.txt && git add -A && git -c user.name=t -c user.email=t@t "
        "commit -qm base && git rev-parse HEAD"
    )
    return ws, r.stdout.strip()


async def test_diff_counts_new_changed_deleted_and_binary_files(tmp_path: Path) -> None:
    ws, base = await _repo(tmp_path)
    await ws.execute("echo b >> a.txt && printf 'x\\n' > new.txt && printf '\\000\\001' > bin.dat")
    diff = await collect_diff(ws, base)
    assert sorted(diff.stats.files) == ["a.txt", "bin.dat", "new.txt"]
    assert (diff.stats.insertions, diff.stats.deletions) == (2, 0)
    assert "GIT binary patch" in diff.patch  # the bytes themselves, so the saved work can be restored
    assert not diff.truncated


async def test_the_agent_is_told_what_a_clone_does_not_bring(tmp_path: Path) -> None:
    ws, base = await _repo(tmp_path)
    assert await missing_parts(ws) == []
    attributes = "# *.zip filter=lfs\n*.txt text\n*.png filter=lfs diff=lfs merge=lfs -text\n"
    await ws.upload(attributes.encode(), f"{ws.workdir}/.gitattributes")
    await ws.upload(b"*.ttf filter=lfs -text\n", f"{ws.workdir}/fonts/.gitattributes")
    module = f"git update-index --add --cacheinfo 160000,{base},vendor/விலை"
    await ws.execute(f"git add -A && {module}")
    submodules, lfs = await missing_parts(ws)
    assert "vendor/விலை" in submodules and "git submodule update --init" in submodules
    assert "(*.png, *.ttf)" in lfs


async def test_many_missing_parts_are_not_all_listed(tmp_path: Path) -> None:
    ws, base = await _repo(tmp_path)
    for n in range(12):
        await ws.execute(f"git update-index --add --cacheinfo 160000,{base},m{n:02}")
    (note,) = await missing_parts(ws)
    assert "m09 and 2 more" in note and "m10" not in note


async def test_the_diff_is_of_a_tree_and_names_every_file_as_git_does(tmp_path: Path) -> None:
    ws, base = await _repo(tmp_path)
    root = ws.local_path(ws.workdir)
    names = ["with space.txt", "line\u2028separator.txt", "ünï.txt", 'quo"te.txt']
    for name in names:
        (root / name).write_text("x\n")
    (root / ".cf-hidden").mkdir()
    (root / ".cf-hidden" / "answer.txt").write_text("x\n")
    diff = await collect_diff(ws, base)
    listed = await ws.execute(f"git -c core.quotepath=off diff --no-renames --name-only {base} {diff.tree}")
    assert sorted(diff.stats.files) == sorted(n for n in listed.stdout.split("\n") if n)
    assert len(diff.stats.files) == len(names), "hidden checks are not part of a change"
    await ws.execute("echo later > later.txt && git add -A")
    same = await ws.execute(f"git diff --name-only {base} {diff.tree}")
    assert "later.txt" not in same.stdout


async def test_saved_work_with_a_binary_file_can_be_restored(tmp_path: Path) -> None:
    """Review finding: without --binary the patch only said "Binary files differ", so resuming dropped all the
    earlier attempt's work as soon as it held one image."""
    ws, base = await _repo(tmp_path)
    await ws.execute("echo b >> a.txt && printf '\\211PNG\\000\\001\\377' > logo.png")
    diff = await collect_diff(ws, base)
    await ws.execute("git reset -q --hard HEAD && git clean -fdq")
    applied = await apply_previous_work(ws, diff.patch)
    assert applied is not None
    assert sorted(applied.files) == ["a.txt", "logo.png"]
    assert (ws.local_path(f"{ws.workdir}/logo.png")).read_bytes() == b"\x89PNG\x00\x01\xff"


async def test_build_output_never_becomes_part_of_the_change(tmp_path: Path) -> None:
    """Review finding: in a repository without a .gitignore, running the tests put __pycache__/ (or npm install put
    node_modules/) into the commit. A tracked file in such a folder is still a change."""
    ws, _ = await _repo(tmp_path)
    await ws.execute(
        "mkdir -p vendor/node_modules/x && echo keep > vendor/node_modules/x/index.js && git add -A && "
        "git -c user.name=t -c user.email=t@t commit -qm vendored"
    )
    base = (await ws.execute("git rev-parse HEAD")).stdout.strip()
    await exclude_build_output(ws)
    await ws.execute(
        "mkdir -p pkg/__pycache__ node_modules/left-pad .pytest_cache && echo x > pkg/__pycache__/m.cpython-312.pyc "
        "&& echo x > node_modules/left-pad/index.js && echo x > .pytest_cache/v && echo 'def f(): ...' > pkg/m.py "
        "&& echo changed > vendor/node_modules/x/index.js"
    )
    diff = await collect_diff(ws, base)
    assert sorted(diff.stats.files) == ["pkg/m.py", "vendor/node_modules/x/index.js"]


async def test_the_users_own_git_settings_change_nothing_about_the_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Directly on a user's computer: their ignore file hid files of the change, and ``diff.noprefix`` or colours made
    a patch that nothing can apply."""
    settings = tmp_path / "gitconfig"
    ignored = tmp_path / "ignore"
    ignored.write_text("*.sql\n")
    settings.write_text(
        f"[core]\n\texcludesFile = {ignored}\n[color]\n\tui = always\n\tdiff = always\n"
        "[diff]\n\tnoprefix = true\n\texternal = echo\n\tmnemonicPrefix = true\n"
    )
    root = tmp_path / "project"
    root.mkdir()
    ws, base = await _repo(root)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(settings))
    await ws.execute("echo b >> a.txt && echo 'create table t();' > schema.sql")
    diff = await collect_diff(ws, base)
    assert sorted(diff.stats.files) == ["a.txt", "schema.sql"]
    assert "diff --git a/a.txt b/a.txt\n" in diff.patch and "\x1b" not in diff.patch
    await ws.execute("git reset -q --hard HEAD && git clean -fdqx")
    applied = await apply_previous_work(ws, diff.patch)
    assert applied is not None and sorted(applied.files) == ["a.txt", "schema.sql"]


async def test_diff_rejects_a_bad_baseline(tmp_path: Path) -> None:
    ws, _ = await _repo(tmp_path)
    with pytest.raises(RepoError):
        await collect_diff(ws, "HEAD; rm -rf /")


async def test_check_timeout(tmp_path: Path) -> None:
    ws, _ = await _repo(tmp_path)
    result, _ = await run_check(ws, "sleep 5", timeout_s=0.5)
    assert result.timed_out and result.exit_code is None and not result.passed


# ------------------------------------------------------------------------------------------------ composition


def test_build_task_runner_wires_sinks_and_options(tmp_path: Path) -> None:
    from codefactory.core import Settings
    from codefactory.runner import build_task_runner

    from .fakes import FakeRepoSource, FakeSandboxProvider

    settings = Settings(artifacts_dir=tmp_path / "runs", profiles_dir=REPO_PROFILES)
    runner = build_task_runner(
        settings,
        console=False,
        keep_sandbox=True,
        sandboxes=FakeSandboxProvider(),
        repo_sources=lambda spec: FakeRepoSource({}),
    )
    assert [type(s).__name__ for s in runner._sinks] == ["JsonlSink"]  # pyright: ignore[reportPrivateUsage]
    assert runner._keep_sandbox is True  # pyright: ignore[reportPrivateUsage]
    with_console = build_task_runner(
        settings, console=True, sandboxes=FakeSandboxProvider(), repo_sources=lambda spec: FakeRepoSource({})
    )
    assert [type(s).__name__ for s in with_console._sinks] == ["ConsoleSink", "JsonlSink"]  # pyright: ignore[reportPrivateUsage]


def test_build_task_runner_defaults_to_the_docker_provider_and_repo_sources(tmp_path: Path) -> None:
    from codefactory.core import Settings
    from codefactory.repo import repo_source_for
    from codefactory.runner import build_task_runner
    from codefactory.sandbox import DockerSandboxProvider

    runner = build_task_runner(Settings(artifacts_dir=tmp_path), console=False)  # Docker is contacted on first use
    assert isinstance(runner._sandboxes, DockerSandboxProvider)  # pyright: ignore[reportPrivateUsage]
    assert runner._repo_sources is repo_source_for  # pyright: ignore[reportPrivateUsage]


def test_profile_store_list(tmp_path: Path) -> None:
    assert [p.name for p in ProfileStore(REPO_PROFILES).list()] == ProfileStore(REPO_PROFILES).names()


# ------------------------------------------------------------------------------------------------ hidden checks


def test_read_hidden_checks(tmp_path: Path) -> None:
    from codefactory.runner.workspace_ops import read_hidden_checks

    (tmp_path / "sub").mkdir()
    (tmp_path / "a.test.js").write_text("ok")
    (tmp_path / "sub" / "b.py").write_bytes(b"\x00bin")
    (tmp_path / "link").symlink_to("/etc/hosts")
    assert read_hidden_checks(str(tmp_path)) == {".cf-hidden/a.test.js": b"ok", ".cf-hidden/sub/b.py": b"\x00bin"}
    with pytest.raises(RepoError):
        read_hidden_checks("relative/dir")
    with pytest.raises(RepoError, match="too large"):
        read_hidden_checks(str(tmp_path), max_bytes=3)


def test_bridge_profiles_name_models_the_sdk_applies_no_family_rules_to() -> None:
    """A bare `gpt-6-luna` makes the OpenHands SDK call the Responses API (its `gpt-6*` rule), which the ACP bridge
    does not serve; the bridge drops the `acp-` prefix before it asks Codex or Antigravity."""
    store = ProfileStore(REPO_PROFILES)
    for name in ("codex-acp", "antigravity-acp"):
        profile = store.get(name)
        assert profile.model.model.startswith("acp-"), name
        assert profile.label, name
