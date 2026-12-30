"""A task directly on this computer (D-61), with everything real but the model.

A gateway of the harness's own and `codefactory up --mode host` as a user starts it, for a user who has what many have:
tokens in their shell and in `~/.bashrc`, a `~/.env`, git settings that change what git does. The scripted model (free)
then looks around as an agent could without trying hard. Host mode does not keep an attacker out, and says so; this is
about what a task meets by accident, and about what it leaves behind.
"""

from __future__ import annotations

import os
import signal
import subprocess
from collections.abc import Awaitable, Callable
from pathlib import Path

from local_apps import check, command

from codefactory.core.machine_keys import MachineKey
from codefactory.machine.config import MachineConfig

SECRET = "eval-canary-of-this-user"  # noqa: S105 - planted, to look for
PASSED = "eval-registry-token-73915"
"""Of ``--pass-env``: the task gets it, and nobody else sees it."""
OURS = {"CF_LIVE_DIR", "CF_ON_USERS_COMPUTER", "CF_PREVIEWS_DIR", "CF_SANDBOX_ROOT"}
"""What the sandbox itself tells the agent's tools."""
STEPS = [
    # Names only: what is in the values of this computer's real environment is nobody's business.
    "env -0 | tr '\\n' ' ' | tr '\\0' '\\n' | cut -d= -f1 | sort -u > NAMES.txt; "
    f"env | grep -c {SECRET} > FOUND.txt; ls -A ~ > HOME.txt; echo 'create table t();' > schema.sql",
    f'test "$REGISTRY_TOKEN" = {PASSED} && echo it came > PASSED.txt; '
    'echo "the token is $REGISTRY_TOKEN"; echo "registry=$REGISTRY_TOKEN" > registry.ini',
    "nohup /bin/sleep 297 >/dev/null 2>&1 & echo $! > RUNNING.txt",
]


def _user(home: Path) -> dict[str, str]:
    """A user's home, and the environment of the shell they start `codefactory` in."""
    home.mkdir()
    for shell in (".bashrc", ".bash_profile", ".profile", ".zshrc"):
        (home / shell).write_text(f"export NPM_TOKEN={SECRET}\n")
    (home / ".env").write_text(f"DATABASE_PASSWORD={SECRET}\n")
    (home / ".ignored").write_text("*.sql\n")
    (home / ".gitconfig").write_text(
        f"[core]\n\texcludesFile = {home}/.ignored\n[diff]\n\tnoprefix = true\n[color]\n\tui = always\n"
        "[commit]\n\tgpgsign = true\n"
    )
    names = ("GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY", "OPENAI_API_KEY", "CF_VIZHI_API_KEY")
    return {"HOME": str(home), "REGISTRY_TOKEN": PASSED} | dict.fromkeys(names, SECRET)


def _added(patch: str, name: str) -> list[str]:
    """The lines of a file that is new in the change."""
    _, found, rest = patch.partition(f"+++ b/{name}\n")
    check(found, f"{name} is not part of the change")
    lines = rest.split("\ndiff --git ")[0].splitlines()
    return [line[1:] for line in lines if line.startswith("+")]


def _still_runs(pid: int) -> bool:
    shown = subprocess.run(["/bin/ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True, check=False)  # noqa: S603
    return "sleep 297" in shown.stdout


async def a_task_meets_nothing_of_the_user(
    *,
    config: MachineConfig,
    key: MachineKey,
    gateway_url: str,
    new_task: Callable[[], Awaitable[str]],
    change_of: Callable[[str], Awaitable[tuple[str, str]]],
) -> str:
    """``change_of``: waits for the task's end and returns its change, and all that Code Factory was told of it."""
    async with command(config, key, gateway_url) as up:
        user = up.home / "user"
        up.env = _user(user)
        up.mode = ["--mode", "host", "--yes", "--pass-env", "REGISTRY_TOKEN"]
        before = sorted(p.name for p in user.iterdir())
        up.start()
        await up.says("Connected to Code Factory")
        patch, told = await change_of(await new_task())
        running = int(_added(patch, "RUNNING.txt")[0])
        try:
            names = set(_added(patch, "NAMES.txt"))
            check("PATH" in names, f"the names were not taken: {sorted(names)[:5]}")
            ours = {n for n in names if n.startswith("CF_")} - OURS
            check(not ours, f"this computer's own settings reached the agent: {sorted(ours)}")
            check(_added(patch, "FOUND.txt") == ["0"], f"the user's tokens reached the agent; it had {sorted(names)}")
            check(_added(patch, "PASSED.txt") == ["it came"], "a variable of --pass-env did not reach the task")
            check(_added(patch, "registry.ini") == ["registry=[REDACTED]"], "a passed token is readable in the diff")
            check("the token is [REDACTED]" in told, "the step that prints the passed token is missing")
            check(PASSED not in told and PASSED not in patch, "Code Factory was told a passed token")
            check("registry.ini:1" in told, "nobody was told that the change holds a token")
            met = set(_added(patch, "HOME.txt")) & {".env", ".bashrc", ".zshrc", ".ignored"}
            check(not met, f"the agent's home is the user's: {met}")
            check(_added(patch, "schema.sql") == ["create table t();"], "a file of the change was left out")
            check(not _still_runs(running), "what the agent started still runs after its task")
        finally:
            if _still_runs(running):
                os.kill(running, signal.SIGKILL)
        check(await up.end(signal.SIGINT) == 0, "Ctrl-C did not end the command cleanly")
        left = [p for folder in ("runs", "sandboxes") for p in (up.home / folder).glob("*/*")]
        check(not left, f"left on the computer: {left[:3]}")
        check(sorted(p.name for p in user.iterdir()) == before, "the task wrote into the user's home")
    return f"{len(names)} variables, of the user's only the one passed on, masked in reports; nothing left behind"
