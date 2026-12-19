"""Verify the benchmark without a model.

For every task in evals/tasks/ this checks that the task file is well formed, and then, inside the sandbox image with
no network:

1. On the untouched fixture, the first check (the fixture's own tests) passes. For a task that expects changes, at
   least one check fails, so the checks really test the task. For a task that expects an explanation, every check
   passes, because making no change is the right outcome.
2. With the reference solution in evals/solutions/<id>.patch applied, every check passes, so the task is solvable
   and the hidden checks agree with the prompt.

Fixture code only ever runs inside a container, never on the host.

Usage:
    uv run --no-project --with pyyaml python evals/verify.py [--image IMAGE] [--only ID ...] [--static]
"""

from __future__ import annotations

import argparse
import io
import re
import subprocess
import sys
import tarfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

EVALS = Path(__file__).resolve().parent
TASKS_DIR = EVALS / "tasks"
FIXTURES_DIR = EVALS / "fixtures"
HIDDEN_DIR = EVALS / "hidden"
SOLUTIONS_DIR = EVALS / "solutions"

WORKDIR = "/workspace/project"
HIDDEN_MOUNT = ".cf-hidden"  # where hidden checks are staged inside the workdir, for the check stage only
CHECK_TIMEOUT_S = 600

KINDS = {"feature", "bugfix", "refactor", "ui", "multi_file", "ambiguous"}
EXPECTS = {"changes", "explanation"}
REQUIRED_KEYS = {"id", "fixture", "kind", "expect", "max_minutes", "prompt", "checks"}
OPTIONAL_KEYS = {"notes"}
MIN_TASKS = 8
ID_PATTERN = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")


@dataclass(frozen=True)
class Task:
    id: str
    fixture: str
    kind: str
    expect: str
    max_minutes: int
    prompt: str
    checks: list[str]

    @property
    def hidden_dir(self) -> Path:
        return HIDDEN_DIR / self.id

    @property
    def solution(self) -> Path:
        return SOLUTIONS_DIR / f"{self.id}.patch"


@dataclass(frozen=True)
class CheckRun:
    command: str
    exit_code: int | None
    output_tail: str

    @property
    def passed(self) -> bool:
        return self.exit_code == 0


# --------------------------------------------------------------------------------------------------------------------
# Static validation
# --------------------------------------------------------------------------------------------------------------------


def load_task(path: Path) -> tuple[Task | None, list[str]]:
    problems: list[str] = []
    try:
        data: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as error:
        return None, [f"{path.name}: not valid YAML: {error}"]
    if not isinstance(data, dict):
        return None, [f"{path.name}: must be a mapping"]

    keys = set(data)
    if missing := REQUIRED_KEYS - keys:
        problems.append(f"{path.name}: missing {sorted(missing)}")
    if unknown := keys - REQUIRED_KEYS - OPTIONAL_KEYS:
        problems.append(f"{path.name}: unknown keys {sorted(unknown)}")
    if problems:
        return None, problems

    task_id, fixture, kind, expect = data["id"], data["fixture"], data["kind"], data["expect"]
    max_minutes, prompt, checks = data["max_minutes"], data["prompt"], data["checks"]
    if not isinstance(task_id, str) or not ID_PATTERN.match(task_id):
        problems.append(f"{path.name}: id must be lowercase words joined by '-'")
    elif path.stem != task_id:
        problems.append(f"{path.name}: id '{task_id}' must match the file name")
    if not isinstance(fixture, str) or not (FIXTURES_DIR / fixture).is_dir():
        problems.append(f"{path.name}: fixture '{fixture}' is not a directory in evals/fixtures")
    if kind not in KINDS:
        problems.append(f"{path.name}: kind must be one of {sorted(KINDS)}")
    if expect not in EXPECTS:
        problems.append(f"{path.name}: expect must be one of {sorted(EXPECTS)}")
    if not isinstance(max_minutes, int) or not 1 <= max_minutes <= 60:
        problems.append(f"{path.name}: max_minutes must be an integer from 1 to 60")
    if not isinstance(prompt, str) or not prompt.strip():
        problems.append(f"{path.name}: prompt must be non-empty text")
    if not isinstance(checks, list) or not checks or not all(isinstance(c, str) and c.strip() for c in checks):
        problems.append(f"{path.name}: checks must be a non-empty list of commands")
    if problems:
        return None, problems

    task = Task(task_id, fixture, kind, expect, max_minutes, prompt, list(checks))
    uses_hidden = any(HIDDEN_MOUNT in check for check in task.checks)
    has_hidden = task.hidden_dir.is_dir() and any(task.hidden_dir.iterdir())
    if uses_hidden and not has_hidden:
        problems.append(f"{task.id}: checks use {HIDDEN_MOUNT} but evals/hidden/{task.id}/ is missing or empty")
    if has_hidden and not uses_hidden:
        problems.append(f"{task.id}: evals/hidden/{task.id}/ exists but no check uses {HIDDEN_MOUNT}")
    if task.expect == "changes" and not task.solution.is_file():
        problems.append(f"{task.id}: expects changes but has no evals/solutions/{task.id}.patch")
    if task.expect == "explanation" and task.solution.exists():
        problems.append(f"{task.id}: expects an explanation, so it must not have a solution patch")
    if task.kind == "ambiguous" and task.expect != "explanation":
        problems.append(f"{task.id}: an ambiguous task should expect an explanation")
    return task, problems


def load_all() -> tuple[list[Task], list[str]]:
    tasks: list[Task] = []
    problems: list[str] = []
    for path in sorted(TASKS_DIR.glob("*.yaml")):
        task, task_problems = load_task(path)
        problems.extend(task_problems)
        if task:
            tasks.append(task)

    ids = [task.id for task in tasks]
    if len(ids) != len(set(ids)):
        problems.append("task ids are not unique")
    if len(tasks) < MIN_TASKS:
        problems.append(f"only {len(tasks)} tasks; the brief asks for at least {MIN_TASKS}")
    if missing_kinds := KINDS - {task.kind for task in tasks}:
        problems.append(f"no task of kind {sorted(missing_kinds)}")
    fixtures = {p.name for p in FIXTURES_DIR.iterdir() if p.is_dir()}
    if unused := fixtures - {task.fixture for task in tasks}:
        problems.append(f"fixtures without tasks: {sorted(unused)}")
    for orphan in sorted(SOLUTIONS_DIR.glob("*.patch")):
        if orphan.stem not in ids:
            problems.append(f"solution without a task: {orphan.name}")
    for orphan in sorted(p for p in HIDDEN_DIR.iterdir() if p.is_dir()):
        if orphan.name not in ids:
            problems.append(f"hidden checks without a task: {orphan.name}")
    return tasks, problems


# --------------------------------------------------------------------------------------------------------------------
# Running in the sandbox image
# --------------------------------------------------------------------------------------------------------------------


def docker(*args: str, stdin: bytes | None = None, timeout: float | None = 120) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(  # noqa: S603 - fixed argument list, no shell on the host
        ["docker", *args],  # noqa: S607 - docker from PATH, like the developer's own shell
        input=stdin,
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def tar_directory(source: Path, arcname: str = ".") -> bytes:
    """A tar of `source`, owned by nobody in particular; extracted as the container's user."""

    def reset(info: tarfile.TarInfo) -> tarfile.TarInfo:
        info.uid = info.gid = 0
        info.uname = info.gname = ""
        return info

    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        archive.add(source, arcname=arcname, filter=reset)
    return buffer.getvalue()


class Sandbox:
    """A throwaway container from the sandbox image: no network, removed on exit."""

    def __init__(self, image: str, label: str) -> None:
        self.image = image
        self.name = f"cf-verify-{label}-{uuid.uuid4().hex[:8]}"

    def __enter__(self) -> Sandbox:
        result = docker(
            "run", "--detach", "--rm", "--name", self.name, "--network", "none",
            "--label", "codefactory.managed=true", "--label", "codefactory.owner=evals-verify",
            "--entrypoint", "sleep", self.image, "infinity",
        )  # fmt: skip
        if result.returncode != 0:
            raise RuntimeError(f"could not start {self.image}: {result.stderr.decode(errors='replace').strip()}")
        return self

    def __exit__(self, *exc: object) -> None:
        docker("rm", "--force", self.name)

    def sh(self, command: str, *, stdin: bytes | None = None, timeout: float = CHECK_TIMEOUT_S) -> CheckRun:
        try:
            result = docker(
                "exec", "--interactive", "--workdir", WORKDIR, self.name, "bash", "-c", command,
                stdin=stdin, timeout=timeout,
            )  # fmt: skip
        except subprocess.TimeoutExpired:
            return CheckRun(command, None, f"timed out after {timeout:.0f}s")
        output = (result.stdout + result.stderr).decode(errors="replace")
        return CheckRun(command, result.returncode, output[-2000:])

    def must(self, command: str, *, stdin: bytes | None = None) -> str:
        run = self.sh(command, stdin=stdin)
        if not run.passed:
            raise RuntimeError(f"`{command}` failed ({run.exit_code}): {run.output_tail}")
        return run.output_tail


def prepare_repo(box: Sandbox, task: Task) -> None:
    """Copy the fixture in and make the baseline commit, as the runner's repo stage does."""
    box.must(f"tar -x -C {WORKDIR}", stdin=tar_directory(FIXTURES_DIR / task.fixture))
    box.must('git init -q && git add -A && git commit -q --allow-empty --no-verify -m "codefactory: baseline"')


def stage_hidden(box: Sandbox, task: Task) -> None:
    if task.hidden_dir.is_dir():
        box.must(f"tar -x -C {WORKDIR}", stdin=tar_directory(task.hidden_dir, HIDDEN_MOUNT))


def run_checks(box: Sandbox, task: Task) -> list[CheckRun]:
    return [box.sh(check) for check in task.checks]


def summarize(runs: list[CheckRun]) -> str:
    return " ".join("pass" if run.passed else ("timeout" if run.exit_code is None else "FAIL") for run in runs)


def verify_task(task: Task, image: str) -> list[str]:
    problems: list[str] = []
    with Sandbox(image, task.id[:24]) as box:
        prepare_repo(box, task)
        stage_hidden(box, task)
        before = run_checks(box, task)
        print(f"  before: {summarize(before)}")
        if not before[0].passed:
            problems.append(f"{task.id}: the fixture's own check fails before any change:\n{before[0].output_tail}")
        if task.expect == "changes" and all(run.passed for run in before):
            problems.append(f"{task.id}: every check passes on the untouched fixture, so the checks prove nothing")
        if task.expect == "explanation":
            for run in before:
                if not run.passed:
                    problems.append(f"{task.id}: `{run.command}` fails with no change:\n{run.output_tail}")
            return problems

        box.must(f"rm -rf {HIDDEN_MOUNT}")
        box.must("git apply --whitespace=nowarn -", stdin=task.solution.read_bytes())
        changed = box.must("git status --porcelain")
        if not changed.strip():
            problems.append(f"{task.id}: the solution patch changes nothing")
        if HIDDEN_MOUNT in changed:
            problems.append(f"{task.id}: the solution patch must not touch {HIDDEN_MOUNT}")
        stage_hidden(box, task)
        after = run_checks(box, task)
        print(f"  after:  {summarize(after)}")
        for run in after:
            if not run.passed:
                problems.append(f"{task.id}: `{run.command}` fails with the reference solution:\n{run.output_tail}")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--image", default="codefactory-sandbox:local", help="sandbox image to run checks in")
    parser.add_argument("--only", action="append", default=[], metavar="ID", help="verify only this task (repeatable)")
    parser.add_argument("--static", action="store_true", help="only validate the task files; do not run Docker")
    args = parser.parse_args(argv)

    tasks, problems = load_all()
    print(f"{len(tasks)} tasks across {len({t.fixture for t in tasks})} fixtures")
    if unknown := set(args.only) - {t.id for t in tasks}:
        problems.append(f"unknown task id(s): {sorted(unknown)}")
    if not args.static and not problems:
        if docker("image", "inspect", args.image).returncode != 0:
            problems.append(f"image {args.image} not found: run sandbox-image/build.sh")
        else:
            for task in tasks:
                if args.only and task.id not in args.only:
                    continue
                print(f"{task.id} ({task.kind}, expects {task.expect})")
                try:
                    problems.extend(verify_task(task, args.image))
                except (RuntimeError, subprocess.TimeoutExpired) as error:
                    problems.append(f"{task.id}: {error}")

    if problems:
        print(f"\n{len(problems)} problem(s):")
        for problem in problems:
            print(f"- {problem}")
        return 1
    print("\nbenchmark OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
