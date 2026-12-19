"""Steps the runner performs inside the sandbox through the agent's workspace: diff, check files, checks."""

from __future__ import annotations

import re
import shlex
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from codefactory.agent import AgentWorkspace
from codefactory.contracts import HIDDEN_CHECKS_DIRNAME, CheckResult, DiffStats
from codefactory.core import REDACTED, RepoError, redact_text

DIFF_MAX_BYTES = 5 * 1024 * 1024
CHECK_TIMEOUT_S = 600.0
OUTPUT_TAIL_CHARS = 2000
HIDDEN_CHECKS_MAX_BYTES = 10 * 1024 * 1024
_SHA = re.compile(r"^[0-9a-f]{7,64}$")
_GIT = "git -c core.quotepath=off"


@dataclass(frozen=True, slots=True)
class CollectedDiff:
    stats: DiffStats
    patch: str
    truncated: bool


async def collect_diff(ws: AgentWorkspace, baseline_sha: str) -> CollectedDiff:
    """Everything the agent changed since the baseline commit, including new files (brief §4.6 step 4)."""
    if not _SHA.match(baseline_sha):
        raise RepoError("bad_baseline", "The repository baseline is not a commit id.")
    staged = await ws.execute(f"{_GIT} add -A", timeout_s=120)
    if staged.exit_code != 0:
        raise RepoError("diff_failed", "Could not stage the agent's changes for the diff.")
    numstat = await ws.execute(f"{_GIT} diff --cached --no-renames --numstat {baseline_sha}", timeout_s=120)
    if numstat.exit_code != 0:
        raise RepoError("diff_failed", "Could not compute the diff.")
    insertions = deletions = 0
    files: list[str] = []
    for line in numstat.stdout.splitlines():
        parts = line.split("\t", 2)
        if len(parts) != 3:
            continue
        added, removed, path = parts
        files.append(path)
        insertions += int(added) if added.isdigit() else 0  # "-" for binary files
        deletions += int(removed) if removed.isdigit() else 0
    patch_r = await ws.execute(f"{_GIT} diff --cached --no-renames {baseline_sha}", timeout_s=300)
    if patch_r.exit_code != 0:
        raise RepoError("diff_failed", "Could not produce the patch.")
    patch, truncated = _cap(patch_r.stdout, DIFF_MAX_BYTES)
    stats = DiffStats(files_changed=len(files), insertions=insertions, deletions=deletions, files=files)
    return CollectedDiff(stats=stats, patch=patch, truncated=truncated)


async def stage_check_files(ws: AgentWorkspace, files: Mapping[str, str | bytes]) -> None:
    """Write files needed only by the checks (e.g. hidden benchmark tests) into the workdir, after the diff."""
    for rel, content in files.items():
        path = PurePosixPath(rel)
        if path.is_absolute() or ".." in path.parts or not path.parts:
            raise RepoError("bad_check_file", f"Check file paths must be relative to the repository: {rel!r}.")
        data = content.encode("utf-8") if isinstance(content, str) else content
        await ws.upload(data, f"{ws.workdir.rstrip('/')}/{path}")


def read_hidden_checks(directory: str, *, max_bytes: int = HIDDEN_CHECKS_MAX_BYTES) -> dict[str, bytes]:
    """Files of ``TaskSpec.hidden_checks_dir`` keyed by their path under ``.cf-hidden/`` (WS1-R1). Blocking.

    Regular files only; symlinks are skipped so nothing outside the directory can be pulled in.
    """
    root = Path(directory)
    if not root.is_absolute() or not root.is_dir():
        raise RepoError("bad_hidden_checks", "The hidden checks directory must be an existing absolute path.")
    files: dict[str, bytes] = {}
    total = 0
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        data = path.read_bytes()
        total += len(data)
        if total > max_bytes:
            raise RepoError("bad_hidden_checks", "The hidden checks directory is too large.")
        files[f"{HIDDEN_CHECKS_DIRNAME}/{path.relative_to(root).as_posix()}"] = data
    return files


async def write_check_env(ws: AgentWorkspace, env: Mapping[str, str]) -> str:
    """Put workspace secrets for the checks into a private file in the sandbox; returns its path.

    The checks source it (``run_check(env_file=...)``); the agent has finished by then and never sees the values.
    Remove it with ``remove_check_env`` once the checks are done."""
    path = f"/tmp/cf-check-env-{uuid.uuid4().hex}"  # noqa: S108 - inside the sandbox
    body = "".join(f"export {name}={shlex.quote(value)}\n" for name, value in sorted(env.items()))
    created = await ws.execute(f"umask 077 && : > {shlex.quote(path)}", timeout_s=30)
    if created.exit_code != 0:
        raise RepoError("check_env_failed", "Could not prepare the check environment.")
    await ws.upload(body.encode(), path)
    return path


async def remove_check_env(ws: AgentWorkspace, path: str) -> None:
    await ws.execute(f"rm -f {shlex.quote(path)}", timeout_s=30)


def _scrub(text: str, secrets: tuple[str, ...]) -> str:
    for value in secrets:
        if len(value) >= 4:
            text = text.replace(value, REDACTED)
    return redact_text(text)


async def run_check(
    ws: AgentWorkspace,
    command: str,
    *,
    timeout_s: float = CHECK_TIMEOUT_S,
    env_file: str | None = None,
    secrets: tuple[str, ...] = (),
) -> tuple[CheckResult, str]:
    """Run one check command in the workdir. Returns the result and the full (redacted) output for the log.

    With ``env_file`` the command runs with those variables exported; ``secrets`` values are removed from the output.
    """
    started = time.monotonic()
    wrapped = f"set -a && . {shlex.quote(env_file)} && set +a && {command}" if env_file else command
    r = await ws.execute(wrapped, timeout_s=timeout_s)
    duration = time.monotonic() - started
    output = _scrub(_join(r.stdout, r.stderr), secrets)
    result = CheckResult(
        command=command,
        exit_code=r.exit_code,
        duration_s=round(duration, 3),
        output_tail=output[-OUTPUT_TAIL_CHARS:],
        timed_out=r.timed_out,
    )
    return result, output


def _join(stdout: str, stderr: str) -> str:
    if stdout and stderr:
        return f"{stdout.rstrip()}\n{stderr}"
    return stdout or stderr


def _cap(text: str, max_bytes: int) -> tuple[str, bool]:
    data = text.encode("utf-8")
    if len(data) <= max_bytes:
        return text, False
    return data[:max_bytes].decode("utf-8", errors="ignore") + "\n…[diff truncated]\n", True
