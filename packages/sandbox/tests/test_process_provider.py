"""ProcessSandboxProvider (D-44): a host-mode sandbox is a folder and an agent-server process group."""

from __future__ import annotations

import asyncio
import json
import os
import random
import shlex
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable
from pathlib import Path

import pytest

from codefactory.contracts import SandboxSpec
from codefactory.core import SandboxError
from codefactory.sandbox.process_provider import (
    TOOLS,
    AgentUser,
    Moment,
    Process,
    ProcessSandboxProvider,
    add_tools,
    elapsed,
    end_user,
    folder_bytes,
    link_tools,
    marked,
    of_the_task,
    processes,
    read_tail,
    started_elsewhere,
    user_processes,
    write_profile,
)

FAKE = Path(__file__).with_name("fake_agent_server.py")
pytestmark = pytest.mark.skipif(os.name != "posix", reason="process groups are POSIX")


def spec(**env: str) -> SandboxSpec:
    return SandboxSpec(image="unused", env=env, ttl_seconds=600)


def provider(tmp_path: Path, *extra: str, environ: dict[str, str] | None = None) -> ProcessSandboxProvider:
    return ProcessSandboxProvider(
        tmp_path / "sandboxes",
        command=[sys.executable, str(FAKE), *extra],
        environ=environ if environ is not None else {"PATH": os.environ["PATH"], "HOME": "/home/me"},
    )


def get(url: str) -> dict[str, object]:
    with urllib.request.urlopen(url, timeout=5) as response:  # noqa: S310 - 127.0.0.1 test server
        return json.loads(response.read())


def same_folder(a: str, b: Path) -> bool:
    return Path(a).resolve() == b.resolve()


def alive(pid: int) -> bool:
    """Not one that has ended and is only listed until somebody asks for it (in a container without an init: nobody)."""
    return pid in processes()


async def test_create_starts_a_server_in_a_private_folder_and_destroy_removes_everything(tmp_path: Path) -> None:
    sandboxes = provider(tmp_path, environ={"PATH": os.environ["PATH"], "HOME": "/home/me", "GITHUB_TOKEN": "ghp_x"})
    handle = await sandboxes.create(spec(FOO="bar"), owner="u", task_id="t1")
    await sandboxes.wait_ready(handle, timeout_s=20)
    assert handle.url.startswith("http://127.0.0.1:")
    root = Path(handle.root)
    assert root.name == "workspace" and (root / "project").is_dir()
    assert oct(root.parent.stat().st_mode & 0o777) == "0o700"

    seen = get(f"{handle.url}/env")
    env = seen["env"]
    assert isinstance(env, dict)
    assert env["FOO"] == "bar"
    assert env["HOME"] == str(root.parent / "home")
    assert "GITHUB_TOKEN" not in env  # the machine's own secrets stay out
    assert env["OH_SESSION_API_KEY_HASHES_0"].startswith("sha256:")
    assert handle.session_key.get_secret_value() not in json.dumps(env)  # only the hash goes in
    assert same_folder(str(seen["cwd"]), root.parent)

    listed = await sandboxes.list(owner="u")
    assert [s.id for s in listed] == [handle.id]
    child = int((root.parent / "child.pid").read_text())
    assert alive(child)

    await sandboxes.destroy(handle.id)
    assert not root.parent.exists()
    assert not alive(child)
    assert await sandboxes.list() == []
    await sandboxes.destroy(handle.id)  # idempotent


async def test_a_spec_cannot_set_a_session_key(tmp_path: Path) -> None:
    sandboxes = provider(tmp_path)
    handle = await sandboxes.create(spec(SESSION_API_KEY="mine", OH_SESSION_API_KEYS_0="mine"), owner="u", task_id="t")
    try:
        await sandboxes.wait_ready(handle, timeout_s=20)
        env = get(f"{handle.url}/env")["env"]
        assert isinstance(env, dict)
        assert "SESSION_API_KEY" not in env and "OH_SESSION_API_KEYS_0" not in env
    finally:
        await sandboxes.destroy(handle.id)


async def test_a_server_that_dies_fails_with_its_output_and_leaves_nothing(tmp_path: Path) -> None:
    sandboxes = provider(tmp_path, "--die")
    handle = await sandboxes.create(spec(), owner="u", task_id="t")
    with pytest.raises(SandboxError, match="boom: could not start"):
        await sandboxes.wait_ready(handle, timeout_s=20)
    assert not Path(handle.root).parent.exists()
    assert await sandboxes.list() == []


async def test_live_url_is_none_and_close_destroys_all(tmp_path: Path) -> None:
    sandboxes = provider(tmp_path)
    one = await sandboxes.create(spec(), owner="u", task_id="a")
    two = await sandboxes.create(spec(), owner="u", task_id="b")
    assert await sandboxes.live_url(one.id) is None
    await sandboxes.close()
    assert not Path(one.root).parent.exists() and not Path(two.root).parent.exists()
    left = [name for _, folders, files in os.walk(tmp_path / "sandboxes") for name in folders + files]
    assert left == [], "the next start would say it removes what an earlier run left"
    await sandboxes.create(spec(), owner="u", task_id="c")  # it can go on
    await sandboxes.close()


def users(n: int) -> list[AgentUser]:
    return [AgentUser(uid=10100 + i, gid=10100 + i, name=f"cf-agent-{i}") for i in range(1, n + 1)]


def test_each_task_has_its_own_home_and_temporary_files(tmp_path: Path) -> None:
    sandboxes = ProcessSandboxProvider(
        tmp_path, run_as=users(2), environ={"HOME": "/root", "PATH": "/bin", "COREPACK_HOME": "/opt/corepack"}
    )
    env = sandboxes._env(spec(), tmp_path / "t", "key", users(1)[0])  # pyright: ignore[reportPrivateUsage]
    assert env["HOME"] == str(tmp_path / "t" / "home")  # never root's, never another task's
    assert env["TMPDIR"] == str(tmp_path / "t" / "tmp") and env["USER"] == "cf-agent-1"
    assert env["COREPACK_HOME"].startswith(env["HOME"])
    plain = ProcessSandboxProvider(tmp_path, environ={"HOME": "/home/me", "CODEX_HOME": "/home/me/.codex"})
    env = plain._env(spec(), tmp_path / "t", "key", None)  # pyright: ignore[reportPrivateUsage]
    # Not the user's: their ~/.bashrc and ~/.gitconfig would be read by all that the agent runs.
    assert env["HOME"] == str(tmp_path / "t" / "home") and "CODEX_HOME" not in env


def test_a_task_finds_the_tools_of_the_users_version_managers(tmp_path: Path) -> None:
    me = tmp_path / "me"
    (me / ".pyenv").mkdir(parents=True)
    (me / ".rustup").mkdir()
    environ = {"HOME": str(me), "PATH": "/bin", "RUSTUP_HOME": "/opt/rustup"}
    sandboxes = ProcessSandboxProvider(tmp_path, environ=environ)
    env = sandboxes._env(spec(), tmp_path / "t", "key", None)  # pyright: ignore[reportPrivateUsage]
    assert env["PYENV_ROOT"] == str(me / ".pyenv")
    assert env["RUSTUP_HOME"] == "/opt/rustup" and "NVM_DIR" not in env


async def test_the_users_shell_settings_do_not_reach_what_the_agent_runs(tmp_path: Path) -> None:
    """Its terminal is ``bash -i``, which reads ~/.bashrc: where many people keep their tokens."""
    me = tmp_path / "me"
    me.mkdir()
    (me / ".bashrc").write_text("export MY_TOKEN=ghp_of_the_user\n")
    (me / ".gitconfig").write_text("[user]\n\tname = Me\n[core]\n\texcludesFile = /home/me/ignore\n")
    sandboxes = provider(tmp_path, environ={"PATH": os.environ["PATH"], "HOME": str(me)})
    handle = await sandboxes.create(spec(), owner="u", task_id="t")
    try:
        await sandboxes.wait_ready(handle, timeout_s=20)
        env = get(f"{handle.url}/env")["env"]
        assert isinstance(env, dict)
        script = "echo token=$MY_TOKEN; git config user.name; git config core.excludesFile; touch ~/.bash_history"
        shell = await asyncio.create_subprocess_exec(
            "bash", "-i", "-c", script, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
        said, _ = await shell.communicate()
        assert said.decode().split("\n") == ["token=", "Code Factory", ""]
        assert sorted(p.name for p in me.iterdir()) == [".bashrc", ".gitconfig"]
        own = Path(env["HOME"])
        assert env["GRADLE_USER_HOME"] == f"{own}/.gradle" and f"-Duser.home={own}" in env["MAVEN_OPTS"]
        if shutil.which("ssh") is None:
            return
        ssh = [*shlex.split(env["GIT_SSH_COMMAND"]), "-G", "github.com"]  # -G: it only prints its settings
        asked = subprocess.run(ssh, env=env, capture_output=True, text=True, check=True).stdout.splitlines()  # noqa: S603, ASYNC221
        assert "identityfile none" in asked and "identityagent none" in asked
        assert f"userknownhostsfile {own}/.ssh/known_hosts" in asked
    finally:
        await sandboxes.destroy(handle.id)


async def test_a_server_built_on_a_users_computer_can_be_attacked_too(tmp_path: Path) -> None:
    """The prompt tells the agent to run cf-attack on what it built: in host mode the command was not there."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("needs node")
    programs = tmp_path / "programs"  # as on a computer that is not our image, which has the command already
    programs.mkdir()
    (programs / "node").symlink_to(node)
    sandboxes = provider(tmp_path, environ={"PATH": f"{programs}:/usr/bin:/bin", "HOME": "/home/me"})
    handle = await sandboxes.create(spec(), owner="u", task_id="t")
    try:
        await sandboxes.wait_ready(handle, timeout_s=20)
        env = get(f"{handle.url}/env")["env"]
        assert isinstance(env, dict)
        run = await asyncio.create_subprocess_exec(
            "bash", "-c", "command -v cf-attack && cf-attack --help", env=env, stdout=asyncio.subprocess.PIPE
        )
        said, _ = await run.communicate()
        assert run.returncode == 0
        where, usage = said.decode().split("\n", 1)
        assert where.startswith(str(tmp_path)) and "--request" in usage
    finally:
        await sandboxes.destroy(handle.id)


def test_nothing_is_added_where_it_is_already_there_or_cannot_run(tmp_path: Path) -> None:
    programs = tmp_path / "programs"
    programs.mkdir()
    bare = {"PATH": str(programs), "HOME": "/Users/me"}
    add_tools(tmp_path / "no-node", bare)
    assert not (tmp_path / "no-node" / "cf-attack").exists()
    for name in ("node", "cf-attack"):
        (programs / name).write_text("#!/bin/sh\n")
        (programs / name).chmod(0o755)
        add_tools(tmp_path / f"with-{name}", bare)
        assert (tmp_path / f"with-{name}" / "cf-attack").exists() == (name == "node")


def test_the_tools_are_those_of_the_image() -> None:
    image = Path(__file__).parents[3] / "sandbox-image" / "attack" / "cf-attack.mjs"
    assert (TOOLS / "cf-attack.mjs").read_bytes() == image.read_bytes(), f"cp {image} {TOOLS}/"


async def test_running_tasks_never_share_a_user(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Users are given out one per running task, given back only once everything of the task is gone, and one whose
    processes could not be ended is never used again."""
    import codefactory.sandbox.process_provider as module

    ended: list[str] = []
    stubborn: set[str] = set()

    def end(user: AgentUser) -> bool:
        ended.append(user.name)
        return user.name not in stubborn

    monkeypatch.setattr(module, "end_user", end)
    monkeypatch.setattr(module, "remove_user_files", lambda _user: None)  # pyright: ignore[reportUnknownLambdaType]
    monkeypatch.setattr(module, "_identity", lambda _user: {})  # pyright: ignore[reportUnknownLambdaType]
    monkeypatch.setattr(os, "chown", lambda *_a, **_k: None)  # pyright: ignore[reportUnknownLambdaType]
    sandboxes = ProcessSandboxProvider(
        tmp_path / "s", command=[sys.executable, str(FAKE)], run_as=users(2), environ={"PATH": os.environ["PATH"]}
    )
    # At the same moment, as a machine with two slots does when it connects (found in the image: both got the first).
    one, two = await asyncio.gather(
        sandboxes.create(spec(), owner="u", task_id="a"), sandboxes.create(spec(), owner="u", task_id="b")
    )
    holders = [r.user.name for r in sandboxes._running.values() if r.user]  # pyright: ignore[reportPrivateUsage]
    assert sorted(holders) == ["cf-agent-1", "cf-agent-2"]
    if sandboxes._running[one.id].user != users(1)[0]:  # pyright: ignore[reportPrivateUsage]
        one, two = two, one
    with pytest.raises(SandboxError, match="No free user"):
        await sandboxes.create(spec(), owner="u", task_id="c")
    stubborn.add("cf-agent-1")
    await sandboxes.destroy(one.id)
    with pytest.raises(SandboxError, match="No free user"):
        await sandboxes.create(spec(), owner="u", task_id="d")  # cf-agent-1 still has a process of the last task
    await sandboxes.destroy(two.id)
    again = await sandboxes.create(spec(), owner="u", task_id="e")
    assert ended[-1] == "cf-agent-2"  # swept clean before it is used again
    await sandboxes.destroy(again.id)


async def test_what_a_task_wrote_is_measured(tmp_path: Path) -> None:
    """In host mode a task had no limit at all: one that writes without end filled the user's disk."""
    sandboxes = provider(tmp_path)
    handle = await sandboxes.create(spec(), owner="u", task_id="t")
    try:
        await sandboxes.wait_ready(handle, timeout_s=20)
        before = await sandboxes.disk_used(handle.id)
        (Path(handle.root) / "project" / "big").write_bytes(b"x" * 5_000_000)
        after = await sandboxes.disk_used(handle.id)
        assert before is not None and after is not None and 4_900_000 < after.total - before.total < 6_000_000
        assert await sandboxes.disk_used(handle.id, with_cache=False) is None, "not each time: it takes a while"
    finally:
        await sandboxes.destroy(handle.id)
    assert await sandboxes.disk_used(handle.id) is None
    assert folder_bytes(tmp_path / "not-there") is None


def test_only_a_plain_log_file_is_read_and_only_its_end(tmp_path: Path) -> None:
    log = tmp_path / "x.log"
    log.write_bytes(b"a" * 300_000 + b"the end")
    assert len(read_tail(log)) == 256 * 1024 and read_tail(log).endswith("the end")
    os.mkfifo(tmp_path / "pipe")
    assert read_tail(tmp_path / "pipe") == ""  # returns at once: nobody ever writes to it
    (tmp_path / "link").symlink_to("/dev/zero")
    with pytest.raises(OSError):
        read_tail(tmp_path / "link")


def test_shared_tools_are_linked_not_copied_or_writable(tmp_path: Path) -> None:
    source = tmp_path / "corepack"
    (source / "v1" / "pnpm" / "12.0.0" / "bin").mkdir(parents=True)
    (source / "lastKnownGood.json").write_text("{}")
    link_tools(source, tmp_path / "mine")
    assert (tmp_path / "mine" / "v1" / "pnpm" / "12.0.0").is_symlink()
    assert not (tmp_path / "mine" / "v1" / "pnpm").is_symlink()  # another version can be added beside it
    assert not (tmp_path / "mine" / "lastKnownGood.json").is_symlink()


def computer(monkeypatch: pytest.MonkeyPatch) -> dict[int, Process]:
    """A Mac at work, as ``ps`` shows it: process, parent, session, when it began. The task began at 1000."""
    monkeypatch.setattr(os, "getpid", lambda: 300)
    return {
        1: Process(0, 1, 0),
        200: Process(1, 1, 10),  # the user's terminal, in the session of all applications
        210: Process(200, 210, 20),  # its shell
        300: Process(210, 210, 30),  # codefactory, typed there
        220: Process(1, 1, 40),  # the user's editor, with unsaved work
        221: Process(220, 1, 41),
        230: Process(220, 230, 50),  # a shell in it
        400: Process(300, 400, 1001),  # the task's agent-server
        410: Process(400, 410, 1010),  # its terminal
        411: Process(410, 410, 1011),  # a command in it
        420: Process(1, 420, 1012),  # a server the agent put in the background, in a session of its own
        500: Process(1, 1, 1020),  # `open -a …`: macOS gives it the task's environment
        501: Process(500, 1, 1021),
        510: Process(500, 510, 1022),  # a shell the user opened in it: it has that environment too
        511: Process(510, 510, 1023),
        600: Process(1, 1, 1030),  # an application the user opened meanwhile, without any of it
    }


def test_what_the_user_has_open_is_never_ended_with_a_task(monkeypatch: pytest.MonkeyPatch) -> None:
    """The agent had opened an application. All applications of a Mac are in one session: with the task every single one
    was ended, the user's editor and Docker too."""
    table = computer(monkeypatch)
    marked = {400, 410, 411, 420, 500, 501, 510, 511}
    task = {400, 410, 411, 420}
    assert of_the_task(table, since=1000, marked=marked, sessions=set(), left=set()) == task
    # Whatever is said to be the task's: the session of all applications, a process in it, one that is older.
    everything = set(table)
    assert of_the_task(table, since=1000, marked=marked, sessions={0, 1, 410, 420}, left={500, 600, 230}) == task
    assert of_the_task(table, since=1000, marked=everything, sessions=everything, left=everything) <= task
    assert of_the_task(table, since=2000, marked=everything, sessions=everything, left=everything) == set()
    # Started again after `kill -9`, from a terminal that a task had opened: it does not end itself.
    table[210] = Process(500, 210, 1040)
    table[300] = Process(210, 210, 1050)
    assert of_the_task(table, since=1000, marked={*marked, 210, 300}, sessions=set(), left=set()) == task


def ended_of(table: dict[int, Process], *, marked: set[int], server: int | None = 400, since: float = 1000) -> set[int]:
    """What ``task_sessions`` and ``end_task_processes`` do, one after the other."""
    roots = marked | ({server} if server else set())
    task = of_the_task(table, since=since, marked=roots, sessions=set(), left=set())
    sessions = {table[pid].session for pid in task} - {0, 1}
    return of_the_task(table, since=since, marked=marked, sessions=sessions, left=set())


def test_a_terminal_the_task_opened_is_spared_though_nothing_says_that_it_did(monkeypatch: pytest.MonkeyPatch) -> None:
    """macOS hides the environment of its own applications, so the Terminal and its shell are not marked. What the user
    runs in there has the task's environment and shows it: the user's own programs were ended."""
    table = computer(monkeypatch)
    table |= {
        520: Process(500, 520, 1022),  # login
        521: Process(520, 520, 1023),  # zsh
        522: Process(521, 520, 1100),  # node, from Homebrew
        523: Process(1, 520, 1101),  # a server the user put in the background there
        530: Process(1, 530, 1024, "/Applications/Docker.app/Contents/MacOS/com.docker.backend"),  # left its parent
        531: Process(530, 530, 1025),
    }
    task = {400, 410, 411, 420}
    assert ended_of(table, marked={400, 411, 420, 522, 523, 530, 531}) == task
    assert ended_of(table, marked=set(table)) == task
    # The browser of its own tests, and git, are the task's, wherever they are installed.
    chrome, xcode = "/Applications/Google Chrome.app/Contents/MacOS/x", "/Applications/Xcode.app/Contents/Developer/x"
    table |= {
        540: Process(410, 540, 1026, chrome),
        541: Process(540, 540, 1027, chrome),
        550: Process(1, 550, 1028, xcode),
    }
    assert ended_of(table, marked={400, 540, 541, 550}) == {400, 410, 411, 540, 541, 550}


def test_a_program_out_of_an_application_that_does_not_run_is_the_tasks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Postgres.app's ``postgres`` and a Gradle daemon on Android Studio's Java were taken for an application's
    helpers, and stayed for ever. They are, only while it is open. An application itself is never ended."""
    postgres = "/Applications/Postgres.app/Contents/Versions/16/bin/postgres"
    java = "/Applications/Android Studio.app/Contents/jbr/Contents/Home/bin/java"
    chrome = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    table = computer(monkeypatch) | {
        560: Process(1, 560, 1030, postgres),
        561: Process(560, 560, 1031, postgres),
        570: Process(1, 570, 1032, java),
        580: Process(1, 580, 1033, chrome),
        581: Process(580, 580, 1034, chrome.replace("MacOS", "Frameworks")),
        590: Process(1, 590, 1035, "/System/Library/CoreServices/Siri.app/Contents/Helpers/x"),
        591: Process(1, 591, 1036, "/Applications/Wall.app/Contents/Extensions/W.appex/Contents/MacOS/W"),
        592: Process(1, 592, 1037, "/Applications/Wall.app/Contents/Library/LoginItems/Start.app/Contents/MacOS/Start"),
    }
    task, both = {400, 410, 411, 420}, {560, 561, 570}
    assert ended_of(table, marked=task | both | {580, 581, 590, 591, 592}) == task | both
    table[601] = Process(1, 1, 5, "/Applications/Postgres.app/Contents/MacOS/PostgresMenuHelper")
    table[602] = Process(1, 602, 5, "/Applications/Android Studio.app/Contents/MacOS/studio")
    assert ended_of(table, marked=task | both | {580, 581, 590, 591, 592}) == task


def test_a_users_own_programs_in_the_folder_of_a_task_are_theirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``cd <the task's folder>; tmux``, to look at its work: the server has no parent, like what a task left there."""
    import codefactory.sandbox.process_provider as module

    table = {pid: one for pid, one in computer(monkeypatch).items() if pid < 400} | {
        700: Process(1, 700, 1100, "/opt/homebrew/bin/tmux"),
        701: Process(700, 701, 1101, "-zsh"),
        710: Process(1, 710, 1102, "/usr/bin/screen"),
        711: Process(710, 711, 1103, "-zsh"),
        720: Process(1, 720, 1104, "/bin/sleep"),  # nothing is known of it but where it works
        730: Process(1, 730, 1105, "/opt/homebrew/bin/node"),
    }
    ended: list[int] = []

    def end(pid: int, _signal: int) -> None:
        ended.append(pid)
        table.pop(pid)

    def told(pids: set[int]) -> Callable[[Path], set[int]]:
        return lambda _folder: pids

    monkeypatch.setattr(module, "processes", lambda: dict(table))
    monkeypatch.setattr(module, "marked", told(set()))
    monkeypatch.setattr(module, "working_in", told({700, 701, 710, 711, 720, 730}))
    monkeypatch.setattr(module, "started_elsewhere", told({700, 730}))
    monkeypatch.setattr(os, "kill", end)
    module.end_task_processes(tmp_path, set(), since=1000)
    assert ended == [720]


async def test_what_shows_that_no_task_started_it_is_told(tmp_path: Path) -> None:
    here = {"PATH": "/usr/bin:/bin"}
    waits = [sys.executable, "-c", "import time; print(1, flush=True); time.sleep(60)"]
    started = [
        await asyncio.create_subprocess_exec(*waits, env=env, stdout=asyncio.subprocess.PIPE)
        for env in (here, here | {"CF_SANDBOX_ROOT": f"{tmp_path}/x"}, {"SOME": "thing"})
    ]
    try:
        for one in started:
            assert one.stdout is not None and await one.stdout.readline()
        theirs, the_tasks, nobody_knows = (one.pid for one in started)
        assert the_tasks in marked(tmp_path) and theirs not in marked(tmp_path)
        assert {theirs, the_tasks, nobody_knows} & started_elsewhere(tmp_path) == {theirs}
    finally:
        for one in started:
            one.kill()
            await one.wait()


def test_nothing_of_an_application_is_ever_a_tasks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Any tree of processes, and everything in it is said to be the task's."""
    monkeypatch.setattr(os, "getpid", lambda: 3)
    rnd = random.Random(8)  # noqa: S311
    for _ in range(3000):
        table = {1: Process(0, 1, 0), 2: Process(1, 1, 0), 3: Process(2, 3, 0)}
        for pid in range(4, rnd.randrange(5, 14)):
            parent = rnd.choice([1, *table])
            table[pid] = Process(parent, rnd.choice([1, pid, table[parent].session]), 2000)
        pids = set(table)
        ended = of_the_task(table, since=1000, marked=pids, sessions=pids, left=pids)
        for pid in pids:
            way = [pid]
            while table[way[-1]].parent > 1 and way[-1] != 3:
                way.append(table[way[-1]].parent)
            if 3 not in way and any(table[one].session <= 1 for one in way):
                assert not ended & way_of_session(table, table[pid].session), (
                    "the application, or what is in its session"
                )
        assert not ended & {1, 2, 3}


def way_of_session(table: dict[int, Process], session: int) -> set[int]:
    return {pid for pid, one in table.items() if one.session == session and session > 1}


async def test_the_number_of_a_server_that_ended_belongs_to_nobody(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The agent-server had ended by itself, and its number was given to a program of the user: with the task that one
    was ended, and all it had started."""
    import codefactory.sandbox.process_provider as module

    asked: list[int | None] = []
    groups: list[int] = []
    sandboxes = provider(tmp_path, "--die")
    handle = await sandboxes.create(spec(), owner="u", task_id="t")
    running = sandboxes._running[handle.id]  # pyright: ignore[reportPrivateUsage]
    await asyncio.wait_for(running.process.wait(), 20)

    def sessions(_folder: Path, server: int | None = None, *, since: float) -> set[int]:
        asked.append(server)
        return set()

    def nothing(_folder: Path, _sessions: set[int] | None = None, *, since: float) -> int:
        return 0

    theirs = {running.process.pid: Process(1, running.process.pid, time.time())}
    monkeypatch.setattr(module, "task_sessions", sessions)
    monkeypatch.setattr(module, "end_task_processes", nothing)
    monkeypatch.setattr(module, "processes", lambda: theirs)
    monkeypatch.setattr(os, "killpg", lambda pid, _signal: groups.append(pid))  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    await sandboxes.destroy(handle.id)
    assert asked == [None] and groups == []


@pytest.mark.parametrize("moved", [-3600, -10, 0, 10, 3600])
@pytest.mark.parametrize("system", ["linux", "darwin"])
def test_a_clock_that_is_set_changes_nothing(monkeypatch: pytest.MonkeyPatch, moved: int, system: str) -> None:
    """Set back by ten seconds, everything looked older than the task, and nothing of it was ended."""
    import codefactory.sandbox.process_provider as module

    clock = {"wall": 5000.0, "steady": 700.0}
    monkeypatch.setattr(sys, "platform", system)
    monkeypatch.setattr(time, "time", lambda: clock["wall"])
    monkeypatch.setattr(module, "_steady", lambda: clock["steady"])
    began = Moment.now()
    clock = {"wall": 5060.0 + moved, "steady": 760.0}  # a minute later, and the clock was set
    booted = clock["wall"] - clock["steady"]

    def said(steady: float, wall: float) -> float:
        """What ``processes`` makes of it: Linux counts from the start of the computer, a Mac keeps the time."""
        return booted + steady if system == "linux" else wall

    table = {
        1: Process(0, 1, 0),
        600: Process(1, 600, said(100, 4400)),  # the user's, ten minutes older than the task
        700: Process(1, 700, said(701, 5001)),  # the task's, before the clock was set
        710: Process(700, 710, said(755, 5055 + moved)),  # and after it
    }
    ended = of_the_task(table, since=began.as_processes_say(), marked={600, 700, 710}, sessions=set(), left=set())
    assert ended == ({600, 700, 710} if system == "darwin" and moved == -3600 else {700, 710})


def test_a_login_shell_finds_the_tasks_tools_first(tmp_path: Path) -> None:
    write_profile(tmp_path, f"/task's/tools:{os.defpath}")
    for shell in ("/bin/sh", "/bin/bash", "/bin/zsh"):
        if os.path.exists(shell):
            env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
            command = [shell, "-l", "-c", 'echo "$PATH"']
            done = subprocess.run(command, env=env, capture_output=True, text=True, check=True)  # noqa: S603
            assert done.stdout.startswith("/task's/tools:"), shell


def test_a_task_makes_no_session_of_the_users_its_own(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import codefactory.sandbox.process_provider as module

    table = computer(monkeypatch)
    ended: list[int] = []

    def told(_folder: Path) -> set[int]:
        return {400, 410, 411, 420, 500, 501}

    def end(pid: int, _signal: int) -> None:
        ended.append(pid)
        table.pop(pid)

    monkeypatch.setattr(module, "processes", lambda: dict(table))
    monkeypatch.setattr(module, "marked", told)
    monkeypatch.setattr(module, "working_in", lambda _folder: {500, 600})  # pyright: ignore[reportUnknownLambdaType]
    monkeypatch.setattr(os, "kill", end)
    monkeypatch.setattr(os, "getsid", lambda _pid: 210)  # pyright: ignore[reportUnknownLambdaType]
    sessions = module.task_sessions(tmp_path, 400, since=1000)
    assert sessions == {400, 410, 420}
    assert module.end_task_processes(tmp_path, {*sessions, 1, 0}, since=1000) == 4 and sorted(ended) == [
        400,
        410,
        411,
        420,
    ]


def test_the_age_of_a_process_is_read() -> None:
    mine = processes()[os.getpid()]
    assert 0 <= time.time() - mine.began < 24 * 3600 and mine.session == os.getsid(0)
    ages = {"00:05": 5, "10:05": 605, "02:10:05": 7805, "3-02:10:05": 3 * 86400 + 7805}
    ages |= {"00:-45": -45, "-66:-35": -3995}  # the clock was set back: this ended the removal of every task
    assert {text: elapsed(text) for text in ages} == ages


def test_nobody_who_also_works_here_is_ended_as_a_whole(monkeypatch: pytest.MonkeyPatch) -> None:
    """``kill -9 -1`` as a user ends all they have: only for the users that the machine image made for tasks."""

    def never(*_: object, **__: object) -> None:
        raise AssertionError("nothing is run")

    monkeypatch.setattr(subprocess, "run", never)
    assert not end_user(AgentUser(uid=os.getuid(), gid=os.getgid(), name="me"))
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    assert not end_user(AgentUser(uid=0, gid=0, name="root"))


@pytest.mark.skipif(sys.platform != "darwin", reason="`open` is a Mac's")
def test_an_application_the_agent_opens_gets_the_users_surroundings(tmp_path: Path) -> None:
    add_tools(tmp_path / "tools", {"PATH": "/usr/bin:/bin", "HOME": "/Users/me and you", "NPM_TOKEN": "secret"})
    command = (tmp_path / "tools" / "open").read_text()
    assert "HOME='/Users/me and you'" in command and "secret" not in command and "env -i" in command


def test_processes_of_a_user_are_found_by_any_of_their_ids(tmp_path: Path) -> None:
    for pid, uid, state in (
        (10, "10101\t10101", "S"),
        (11, "0\t10101", "S"),
        (12, "10102\t10102", "S"),
        (13, "10101", "Z"),
    ):
        (tmp_path / str(pid)).mkdir()
        (tmp_path / str(pid) / "status").write_text(f"Name:\tx\nState:\t{state} (x)\nUid:\t{uid}\n")
    (tmp_path / "self").mkdir()
    assert sorted(user_processes(10101, tmp_path)) == [10, 11]


async def test_a_process_that_left_its_group_ends_with_its_task(tmp_path: Path) -> None:
    """cf-live starts dev servers in a session of their own: they outlived the task (and its agent-server)."""
    sandboxes = provider(tmp_path)
    handle = await sandboxes.create(spec(), owner="u", task_id="t")
    await sandboxes.wait_ready(handle, timeout_s=20)
    detached = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "import time; time.sleep(300)", start_new_session=True,
        env={"PATH": os.environ["PATH"], "CF_SANDBOX_ROOT": handle.root},
    )  # fmt: skip
    assert alive(detached.pid)
    await sandboxes.destroy(handle.id)
    assert await asyncio.wait_for(detached.wait(), timeout=10) == -signal.SIGKILL


async def test_a_removal_that_is_cancelled_goes_on_to_its_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A task over a limit is removed by the runner's watch, which is cancelled when the run ends: what the task wrote,
    and what it had started, stayed on the computer."""
    import codefactory.sandbox.process_provider as module

    began = asyncio.Event()
    loop = asyncio.get_running_loop()
    ends = module.end_task_processes

    def slowly(folder: Path, sessions: set[int] | None = None, *, since: float) -> int:
        loop.call_soon_threadsafe(began.set)
        time.sleep(0.2)
        return ends(folder, sessions, since=since)

    monkeypatch.setattr(module, "end_task_processes", slowly)
    sandboxes = provider(tmp_path)
    handle = await sandboxes.create(spec(), owner="u", task_id="t")
    await sandboxes.wait_ready(handle, timeout_s=20)
    server = module.task_sessions(Path(handle.root).parent, since=0)
    assert server and all(alive(pid) for pid in server)
    watch = asyncio.create_task(sandboxes.destroy(handle.id))
    await began.wait()
    watch.cancel()
    await asyncio.wait({watch})
    await sandboxes.destroy(handle.id)  # the end of the run: it waits for the removal that is under way
    assert not folder_bytes(Path(handle.root)) and not any(alive(pid) for pid in server)
    assert await sandboxes.list() == []


async def test_programs_of_the_system_that_the_agent_left_running_end_with_its_task(tmp_path: Path) -> None:
    """macOS hides the environment of /bin/sleep: found by the terminal it was started in, or by where it works."""
    sandboxes = provider(tmp_path, "--terminal")
    handle = await sandboxes.create(spec(), owner="u", task_id="t")
    await sandboxes.wait_ready(handle, timeout_s=20)
    folder = Path(handle.root).parent
    left = [int((folder / f"{name}.pid").read_text()) for name in ("gone", "open")]
    # What the user does in that folder is theirs: a terminal of their own, which somebody started.
    theirs = await asyncio.create_subprocess_exec("/bin/sleep", "300", cwd=folder / "workspace", start_new_session=True)
    try:
        assert all(alive(pid) for pid in left)
        await sandboxes.destroy(handle.id)
        assert [pid for pid in left if alive(pid)] == []
        assert theirs.returncode is None and alive(theirs.pid)
    finally:
        theirs.kill()
        await theirs.wait()


async def test_what_a_killed_command_left_running_ends_with_the_next_start(tmp_path: Path) -> None:
    dead = tmp_path / "sandboxes" / "999999-deadbeef" / "proc-aaaaaaaaaaaa" / "workspace"
    dead.mkdir(parents=True)
    script = "nohup /bin/sleep 294 >/dev/null 2>&1 & echo $!"
    shell = await asyncio.create_subprocess_exec(
        "/bin/sh", "-c", script, cwd=dead, env={"CF_SANDBOX_ROOT": str(dead)},
        stdout=asyncio.subprocess.PIPE, start_new_session=True,
    )  # fmt: skip
    said, _ = await shell.communicate()
    assert alive(int(said))
    provider(tmp_path).sweep_stale()
    assert not alive(int(said)) and not dead.exists()


HOLDS = """
import sys, time
from pathlib import Path
from codefactory.sandbox.process_provider import hold
folder = Path(sys.argv[1]); folder.mkdir(parents=True); assert hold(folder) is not None
print("held", flush=True); time.sleep(60)
"""


async def test_a_killed_commands_folder_goes_though_its_number_is_in_use_again(tmp_path: Path) -> None:
    """A machine container that was killed starts again with the same few process numbers: another program (or a thread)
    had the number of the command from before, and what it left stayed (harness, L3)."""
    base = tmp_path / "sandboxes"
    folder = base / f"{os.getppid()}-deadbeef"  # a number that is alive and not ours
    other = await asyncio.create_subprocess_exec(
        sys.executable, "-c", HOLDS, str(folder), stdout=asyncio.subprocess.PIPE
    )
    assert other.stdout is not None and await other.stdout.readline() == b"held\n"
    (folder / "proc-aaaaaaaaaaaa").mkdir()
    assert provider(tmp_path).sweep_stale() == [], "it is in use"
    other.kill()
    await other.wait()
    assert provider(tmp_path).sweep_stale() == [folder.name] and not folder.exists()


async def test_a_folder_in_use_is_left_alone_whatever_its_number(tmp_path: Path) -> None:
    folder = tmp_path / "sandboxes" / "999999-deadbeef"  # no such process: seen from another container, say
    other = await asyncio.create_subprocess_exec(
        sys.executable, "-c", HOLDS, str(folder), stdout=asyncio.subprocess.PIPE
    )
    try:
        assert other.stdout is not None and await other.stdout.readline() == b"held\n"
        assert provider(tmp_path).sweep_stale() == [] and folder.exists()
    finally:
        other.kill()
        await other.wait()


async def test_a_folder_of_an_older_version_is_told_by_its_number(tmp_path: Path) -> None:
    base = tmp_path / "sandboxes"
    alive_, gone = base / f"{os.getppid()}-deadbeef", base / "999999-deadbeef"
    alive_.mkdir(parents=True)
    gone.mkdir()
    assert provider(tmp_path).sweep_stale() == [gone.name] and alive_.exists()


async def test_what_left_the_folder_of_a_killed_command_ends_too(tmp_path: Path) -> None:
    """``(cd / && nohup sleep 295 &)``: macOS does not show the environment of its own programs, and it no longer works
    in the task's folder. Only its session still tells, as long as the one who started it is there."""
    work = tmp_path / "sandboxes" / "999999-deadbeef" / "proc-aaaaaaaaaaaa" / "workspace"
    work.mkdir(parents=True)
    script = (
        "import subprocess as s, time; print(s.Popen(['/bin/sleep', '295'], cwd='/').pid, flush=True); time.sleep(99)"
    )
    server = await asyncio.create_subprocess_exec(
        sys.executable, "-c", script, cwd="/", env={"CF_SANDBOX_ROOT": str(work)},
        stdout=asyncio.subprocess.PIPE, start_new_session=True,
    )  # fmt: skip
    assert server.stdout is not None
    left = int(await server.stdout.readline())
    assert alive(left)
    provider(tmp_path).sweep_stale()
    assert not alive(left)
    assert await asyncio.wait_for(server.wait(), 5) == -signal.SIGKILL


async def test_folders_of_a_process_that_died_are_removed_on_the_next_start(tmp_path: Path) -> None:
    base = tmp_path / "sandboxes"
    dead = base / "999999-deadbeef" / "proc-aaaaaaaaaaaa" / "workspace"
    dead.mkdir(parents=True)
    (dead / "secret.env").write_text("TOKEN=x")
    legacy = base / "proc-bbbbbbbbbbbb"
    legacy.mkdir(parents=True)
    import os

    living = base / f"{os.getppid()}-cafef00d"  # our parent is alive: another codefactory's folder stays
    living.mkdir(parents=True)
    unrelated = base / "notes"
    unrelated.mkdir()
    sandboxes = provider(tmp_path)
    handle = await sandboxes.create(spec(), owner="u", task_id="t")
    try:
        assert not (base / "999999-deadbeef").exists() and not legacy.exists()
        assert living.exists() and unrelated.exists()
        assert Path(handle.root).parent.parent.name.startswith(f"{os.getpid()}-")
    finally:
        await sandboxes.destroy(handle.id)
