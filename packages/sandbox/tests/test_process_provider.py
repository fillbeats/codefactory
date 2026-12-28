"""ProcessSandboxProvider (D-44): a host-mode sandbox is a folder and an agent-server process group."""

from __future__ import annotations

import json
import os
import sys
import urllib.request
from pathlib import Path

import pytest

from codefactory.contracts import SandboxSpec
from codefactory.core import SandboxError
from codefactory.sandbox.process_provider import ProcessSandboxProvider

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
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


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
    assert env["HOME"] == "/home/me"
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


def test_a_separate_agent_user_gets_its_identity_and_home(tmp_path: Path) -> None:
    from codefactory.sandbox.process_provider import AgentUser

    sandboxes = ProcessSandboxProvider(
        tmp_path, run_as=AgentUser(uid=10001, gid=10001, home="/home/agent"), environ={"HOME": "/root", "PATH": "/bin"}
    )
    assert sandboxes._identity() == {"user": 10001, "group": 10001, "extra_groups": []}  # pyright: ignore[reportPrivateUsage]
    env = sandboxes._env(spec(), tmp_path / "t", "key")  # pyright: ignore[reportPrivateUsage]
    assert env["HOME"] == "/home/agent"  # never the privileged process's home (its key lives there)
    assert ProcessSandboxProvider(tmp_path)._identity() == {}  # pyright: ignore[reportPrivateUsage]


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
