"""Steps the runner performs inside the sandbox through the agent's workspace: diff, check files, checks."""

from __future__ import annotations

import re
import shlex
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from codefactory.agent import AgentWorkspace, read_exactly
from codefactory.contracts import HIDDEN_CHECKS_DIRNAME, CheckResult, DiffStats
from codefactory.core import REDACTED, AgentError, RepoError, redact_text

DIFF_MAX_BYTES = 5 * 1024 * 1024
NAMES_MAX_BYTES = 5 * 1024 * 1024
CHECK_TIMEOUT_S = 600.0
OUTPUT_TAIL_CHARS = 2000
HIDDEN_CHECKS_MAX_BYTES = 10 * 1024 * 1024
_SHA = re.compile(r"^[0-9a-f]{7,64}$")
# Without the settings of whoever's home the sandbox has: on a user's own machine, a list of files their git ignores
# once left a new file out of the change, and their colours made the saved patch useless.
_GIT = "GIT_CONFIG_GLOBAL=/dev/null git -c core.quotepath=off"
# As it is, whatever the repository's own settings say: no program that shows it differently (diff.external, a text
# converter), nothing left out, no list of files that gives the order (one that is not there is an error), and the form
# ``git apply`` reads.
DIFF = (
    f"{_GIT} diff --no-renames --no-ext-diff --no-textconv --no-color --no-relative --submodule=short"
    " --ignore-submodules=none --src-prefix=a/ --dst-prefix=b/ --inter-hunk-context=0 -O/dev/null"
)


@dataclass(frozen=True, slots=True)
class CollectedDiff:
    stats: DiffStats
    patch: str
    truncated: bool
    tree: str
    """The git tree the diff was taken of. Committing exactly this tree is what makes the diff the user reviews and
    the commit the same thing: the index can still change (a process the agent left running), a tree cannot."""


async def collect_diff(ws: AgentWorkspace, baseline_sha: str) -> CollectedDiff:
    """Everything the agent changed since the baseline commit, including new files (brief §4.6 step 4)."""
    if not _SHA.match(baseline_sha):
        raise RepoError("bad_baseline", "The repository baseline is not a commit id.")
    staged = await ws.execute(
        # .cf-hidden/ (hidden checks) as it is in the base, normally absent: never part of a change.
        f"{_GIT} add -A && {_GIT} reset -q {baseline_sha} -- {HIDDEN_CHECKS_DIRNAME} && {_GIT} write-tree",
        timeout_s=120,
    )
    tree = staged.stdout.strip().splitlines()[-1].strip() if staged.stdout.strip() else ""
    if staged.exit_code != 0 or not _SHA.match(tree):
        raise RepoError("diff_failed", "Could not stage the agent's changes for the diff.")
    numstat = await read_exactly(
        ws, f"{DIFF} --numstat {baseline_sha} {tree}", max_bytes=NAMES_MAX_BYTES, timeout_s=120
    )
    if not numstat.ok:
        raise RepoError("diff_failed", "Could not compute the diff.")
    if numstat.cut:  # the list of files is what the user reviews: never a part of it
        raise RepoError("change_too_large", "The change touches too many files to review.")
    insertions = deletions = 0
    files: list[str] = []
    for line in numstat.text()[0].split("\n"):  # not splitlines: a name may hold a character it splits at
        parts = line.split("\t", 2)
        if len(parts) != 3:
            continue
        added, removed, path = parts
        files.append(path)
        insertions += int(added) if added.isdigit() else 0  # "-" for binary files
        deletions += int(removed) if removed.isdigit() else 0
    # --binary: the bytes of binary files too, so the saved work can be applied again on resume (a plain diff only
    # says "Binary files differ", and then the whole patch is refused).
    # Byte for byte: this is what the user reviews, and what a later attempt starts from.
    whole = await read_exactly(ws, f"{DIFF} --binary {baseline_sha} {tree}", max_bytes=DIFF_MAX_BYTES, timeout_s=300)
    if not whole.ok:
        raise RepoError("diff_failed", "Could not produce the patch.")
    patch, is_utf8 = whole.text()
    if whole.cut:
        patch += f"\n{_TRUNCATED_MARK}\n"
    elif not is_utf8:
        patch += f"\n{_NOT_UTF8_MARK}\n"
    stats = DiffStats(files_changed=len(files), insertions=insertions, deletions=deletions, files=files)
    return CollectedDiff(stats=stats, patch=patch, tree=tree, truncated=whole.cut)


# Build and tool output that is never part of a change, even in a repository whose .gitignore forgets it (review
# finding: pytest or npm install in such a repository put __pycache__/ or node_modules/ into the pull request). In
# .git/info/exclude: it applies to new files only (a tracked file is still a change) and is never committed.
BUILD_OUTPUT_EXCLUDES = (
    "node_modules/",
    "__pycache__/",
    "*.py[cod]",
    ".pytest_cache/",
    ".mypy_cache/",
    ".ruff_cache/",
    ".tox/",
    ".venv/",
    "*.egg-info/",
    ".next/",
    ".turbo/",
    ".DS_Store",
)


SHOWN_PATHS = 10


async def missing_parts(ws: AgentWorkspace) -> list[str]:
    """What a clone of this repository does not bring, told to the agent: submodules (other repositories, whose
    folders are empty) and Git LFS files (a few lines of text where the image should be). An agent that does not know
    it takes them for broken and replaces them. When it cannot be found out, nothing is said."""
    modules = [
        line.partition("\t")[2] for line in await _lines(ws, f"{_GIT} ls-files -s") if line.startswith("160000 ")
    ]
    rules = [
        line.split()[0]  # for files that are there, and for files to come
        for line in await _lines(ws, f"{_GIT} grep -h -I 'filter=lfs' -- .gitattributes '**/.gitattributes'")
        if not line.lstrip().startswith("#")
    ]
    notes: list[str] = []
    if modules:
        notes.append(
            f"These folders are other repositories (git submodules) and are empty here: {_some(modules)}. "
            "`git submodule update --init <folder>` fetches one that is public. What you change inside them is not "
            "part of the change you deliver; if the task needs that, say so at the end."
        )
    if rules:
        notes.append(
            f"This repository keeps some files in Git LFS ({_some(rules)}). Here they are short text files that point "
            "to the real ones, which are not available. They are not broken: do not replace or edit them, and do not "
            "add new files with such names (they would be stored in the wrong place). If the task needs that, say so "
            "at the end."
        )
    return notes


async def _lines(ws: AgentWorkspace, command: str) -> list[str]:
    try:
        out = await read_exactly(ws, command, max_bytes=NAMES_MAX_BYTES, timeout_s=60)
    except AgentError:
        return []
    return [line for line in out.text()[0].split("\n") if line.strip()] if out.ok else []


def _some(names: list[str]) -> str:
    unique = list(dict.fromkeys(short_path(name) for name in names))
    more = f" and {len(unique) - SHOWN_PATHS} more" if len(unique) > SHOWN_PATHS else ""
    return ", ".join(unique[:SHOWN_PATHS]) + more


async def exclude_build_output(ws: AgentWorkspace) -> None:
    """Keep build and tool output out of the change (see BUILD_OUTPUT_EXCLUDES)."""
    lines = "\n".join(["# Code Factory: build and tool output is never part of a change", *BUILD_OUTPUT_EXCLUDES])
    r = await ws.execute(
        f"mkdir -p .git/info && printf '%s\\n' {shlex.quote(lines)} >> .git/info/exclude", timeout_s=30
    )
    if r.exit_code != 0:
        raise RepoError("workspace_failed", "Could not prepare the repository's ignore rules.")


# ---------------------------------------------------------------------------------------------------- resuming

# Inside the checkout's .git: in the sandbox, never part of the change, removed after use.
RESUME_PATCH_NAME = ".git/codefactory-resume.patch"
_TRUNCATED_MARK = "…[diff truncated]"
_NOT_UTF8_MARK = "…[not UTF-8]"
"""The last line of a patch of a file in another encoding: its letters are not in the text, so it is only shown."""


@dataclass(frozen=True, slots=True)
class AppliedWork:
    """The earlier attempt's saved work, now in the working tree."""

    files: list[str]
    three_way: bool  # applied with a 3-way merge (the base had moved), not as a plain patch
    conflicts: list[str] = field(default_factory=lambda: [])  # files left with conflict markers for the agent


async def apply_previous_work(ws: AgentWorkspace, patch: str) -> AppliedWork | None:
    """Applies an earlier attempt's saved diff to the fresh checkout. None when there is nothing usable (empty or
    truncated patch) or it does not apply: the working tree is then back to the clean checkout, so the task simply
    starts fresh. Never raises for a patch that does not fit."""
    if not patch.strip() or patch.rstrip().endswith((f"\n{_TRUNCATED_MARK}", f"\n{_NOT_UTF8_MARK}")):
        return None
    patch_path = f"{ws.workdir}/{RESUME_PATCH_NAME}"
    await ws.upload(patch.encode("utf-8"), patch_path)
    try:
        applied_with: str | None = None
        conflicts: list[str] = []
        for mode in ("plain", "3way"):
            flags = "--whitespace=nowarn" + (" --3way" if mode == "3way" else "")
            r = await ws.execute(f"{_GIT} apply {flags} {RESUME_PATCH_NAME}", timeout_s=120)
            if r.exit_code == 0:
                applied_with = mode
                break
            if mode == "3way":
                # Someone changed the same lines on the branch since (a rename pushed while a redesign ran): the merge
                # applied everything else and left conflict markers in those files. Keep it for the agent to resolve,
                # instead of throwing the whole earlier attempt away.
                unmerged, conflicts = await _names(ws, f"{_GIT} diff --name-only --diff-filter=U", timeout_s=60)
                if unmerged and conflicts:
                    applied_with = mode
                    break
            # A failed apply (a 3-way one may leave conflict markers) must not leave anything behind.
            await _clean_checkout(ws)
        if applied_with is None:
            return None
        listed, files = await _names(
            ws, f"{_GIT} add -A && {_GIT} diff --cached --no-renames --name-only HEAD", timeout_s=120
        )
        if not listed:
            await _clean_checkout(ws)
            return None
        return AppliedWork(files=files, three_way=applied_with == "3way", conflicts=conflicts)
    finally:
        await ws.execute(f"rm -f {RESUME_PATCH_NAME}", timeout_s=30)


async def _names(ws: AgentWorkspace, command: str, *, timeout_s: float) -> tuple[bool, list[str]]:
    """Whether git could list the files, and their names."""
    listed = await read_exactly(ws, command, max_bytes=NAMES_MAX_BYTES, timeout_s=timeout_s)
    return listed.ok, [line for line in listed.text()[0].split("\n") if line.strip()]


async def _clean_checkout(ws: AgentWorkspace) -> None:
    await ws.execute(f"{_GIT} reset -q --hard HEAD && {_GIT} clean -fdq", timeout_s=120)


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


PLAIN_VALUES = frozenset(
    {
        *("true", "false", "null", "none", "test", "debug", "info", "warn", "error", "local", "localhost"),
        *("development", "staging", "production", "0.0.0.0", "127.0.0.1", "3000", "5432", "6379", "8000", "8080"),  # noqa: S104
    }
)
"""Settings that users keep with their secrets (``NODE_ENV=test``). Taking them out would hide half of what a check
says from the agent that has to understand it."""


def _scrub(text: str, secrets: tuple[str, ...]) -> str:
    for value in secrets:
        if len(value) >= 4 and value.lower() not in PLAIN_VALUES:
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


PATH_CHARS = 300


def short_path(path: str) -> str:
    return path if len(path) <= PATH_CHARS else "…" + path[1 - PATH_CHARS :]


def _join(stdout: str, stderr: str) -> str:
    if stdout and stderr:
        return f"{stdout.rstrip()}\n{stderr}"
    return stdout or stderr
