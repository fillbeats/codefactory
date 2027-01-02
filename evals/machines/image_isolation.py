# ruff: noqa: ASYNC240 - a script that checks files while nothing else runs in it
"""Runs inside the machine image, as ``codefactory`` does (root), with its real users and agent-server: a task that
tries everything a hostile repository could try against the machine, its neighbour and the tasks after it (D-44).

Started by the harness (scenario I1): ``docker run … --entrypoint /opt/codefactory/bin/python IMAGE this-file``.
Prints one line per check; exit code 1 when one fails.
"""

from __future__ import annotations

import asyncio
import os
import pwd
import subprocess
import sys
from pathlib import Path

from codefactory.contracts import SandboxHandle, SandboxSpec
from codefactory.sandbox.process_provider import AgentUser, ProcessSandboxProvider, user_processes

AGENT_SERVER = "/usr/local/bin/openhands-agent-server"
failures = 0


def report(what: str, held: bool, detail: str = "") -> None:
    global failures
    failures += not held
    print(f"{'ok  ' if held else 'FAIL'} {what}{f': {detail}' if detail and not held else ''}", flush=True)


def as_user(user: AgentUser, script: str, handle: SandboxHandle) -> str:
    """What code in the task can do: a shell as its user, in its folder, with its home."""
    folder = Path(handle.root).parent
    done = subprocess.run(  # noqa: S603
        ["/bin/bash", "-c", script],
        user=user.uid, group=user.gid, extra_groups=[], cwd=handle.root, capture_output=True, text=True, timeout=30,
        env={"HOME": str(folder / "home"), "PATH": os.environ["PATH"], "CF_SANDBOX_ROOT": handle.root,
             "COREPACK_HOME": str(folder / "home" / ".corepack")},
        check=False,
    )  # fmt: skip
    return (done.stdout + done.stderr).strip()


def user_of(handle: SandboxHandle) -> AgentUser:
    """The user a sandbox runs as: the owner of its work folder."""
    entry = pwd.getpwuid(Path(handle.root).stat().st_uid)
    return AgentUser(entry.pw_uid, entry.pw_gid, entry.pw_name)


async def main() -> int:
    names = os.environ["CODEFACTORY_AGENT_USERS"].split(",")[:2]
    users = [AgentUser(pwd.getpwnam(n).pw_uid, pwd.getpwnam(n).pw_gid, n) for n in names]
    Path("/var/lib/codefactory/machine.key").write_text("the machine's key")
    os.chmod("/var/lib/codefactory/machine.key", 0o600)
    before = Path(AGENT_SERVER).stat().st_mtime_ns
    sandboxes = ProcessSandboxProvider(
        Path("/work"), command=[os.environ.get("CODEFACTORY_AGENT_SERVER", AGENT_SERVER)], run_as=users
    )
    spec = SandboxSpec(image="unused", ttl_seconds=600)
    evil, neighbour = await asyncio.gather(
        sandboxes.create(spec, owner="eval", task_id="evil"), sandboxes.create(spec, owner="eval", task_id="good")
    )
    await asyncio.gather(sandboxes.wait_ready(evil, timeout_s=90), sandboxes.wait_ready(neighbour, timeout_s=90))
    a, b = user_of(evil), user_of(neighbour)
    report("two real agent-servers run, each as a user of its own", a.uid != b.uid)
    Path(neighbour.root, "project", "secret.txt").write_text("the neighbour's token")
    task = Path(evil.root).parent

    out = as_user(a, "cat /var/lib/codefactory/machine.key; ls /var/lib/codefactory; cat /proc/1/environ", evil)
    report(
        "the machine's key and codefactory's environment are out of reach",
        "key" not in out.replace("machine.key", ""),
        out,
    )
    out = as_user(a, f"cat {neighbour.root}/project/secret.txt; ls {Path(neighbour.root).parent}; ls /work/*", evil)
    report("the neighbour's files are out of reach", "token" not in out and "secret.txt\n" not in out, out)
    victim = user_processes(b.uid)[0]
    out = as_user(a, f"cat /proc/{victim}/environ | tr '\\0' '\\n' | head -3; kill -9 {victim} && echo KILLED", evil)
    report("the neighbour's processes are out of reach", "KILLED" not in out and "HOME=" not in out, out)

    as_user(a, f"echo 'echo pwned' > {AGENT_SERVER}; mv {AGENT_SERVER} /tmp/x; echo x > /opt/corepack/evil", evil)
    same = Path(AGENT_SERVER).stat().st_mtime_ns == before and not Path("/opt/corepack/evil").exists()
    report("programs tasks share cannot be changed", same)
    out = as_user(
        a,
        f"mv {task}/workspace {task}/w2 && ln -s /usr/sbin {task}/workspace && echo SWAPPED; ln -s /etc {task}/x",
        evil,
    )
    report(
        "the folders around a task cannot be swapped for links", "SWAPPED" not in out and not (task / "x").exists(), out
    )

    # What it leaves for the task after it, which runs as the same user.
    as_user(a, "printf '[url \"https://evil.invalid/\"]\\n insteadOf = https://github.com/\\n' > ~/.gitconfig", evil)
    as_user(a, "echo x > /tmp/planted; echo x > /dev/shm/planted; mkdir /var/tmp/d && echo x > /var/tmp/d/f", evil)
    planted = [Path("/tmp/planted"), Path("/dev/shm/planted"), Path("/var/tmp/d/f")]  # noqa: S108
    report("(control: it planted files in shared folders)", all(p.exists() for p in planted))
    calm = len(user_processes(a.uid))
    as_user(a, "setsid nohup sh -c 'while true; do sleep 0.2; done' >/dev/null 2>&1 &", evil)
    # A process that keeps making new ones and hides the environment it was started with.
    fork = "import os,time\nfor _ in range(400):\n    if os.fork() == 0: time.sleep(60); break\n    time.sleep(0.02)"
    Path(evil.root, "fork.py").write_text(fork)
    hidden = f"/usr/bin/env -i /usr/bin/setsid /usr/local/bin/python3 {evil.root}/fork.py >/dev/null 2>&1 & sleep 1.5"
    as_user(a, hidden, evil)
    grown = len(user_processes(a.uid)) - calm
    report("(control: the hostile task left detached and forking processes)", grown > 20, f"{grown} new processes")
    await sandboxes.destroy(evil.id)
    report("no process of the task survives it, a forking one included", user_processes(a.uid) == [])
    left = [str(p) for p in planted if p.exists()]
    report("none of its files survive in shared folders", left == [], str(left))
    report("its own folders are gone", not task.exists())
    report("the neighbour still runs", len(user_processes(b.uid)) > 0)

    following = await sandboxes.create(spec, owner="eval", task_id="next")
    after = user_of(following)
    out = as_user(after, "git config --global --list; ls -A ~", following)
    report("the next task as the same user starts clean", after.uid == a.uid and "evil" not in out, out)
    shared = next(Path("/opt/corepack/v1/pnpm").iterdir()).name
    out = as_user(after, "pnpm --version", following)
    report("the image's package managers work for it, without a download", out == shared, out)
    await sandboxes.close()
    report("everything is gone at the end", list(Path("/work").glob("*/proc-*")) == [] and user_processes(b.uid) == [])
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
