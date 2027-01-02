"""Time Code Factory's own part of a task: everything that is not the model.

The real runner, the real sandbox image and agent-server, real git; the model is the scripted one, which answers at
once. What is left is what every task pays, whatever model it uses.

    uv run python evals/perf/bench.py --runs 10 --out /tmp/after.json
    uv run python evals/perf/bench.py --compare /tmp/before.json /tmp/after.json

Needs Docker and the sandbox image (``sandbox-image/build.sh``). The script must run from the repository root.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import shutil
import statistics
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from codefactory.agent import mock_model
from codefactory.agent import openhands_engine as engine_module
from codefactory.contracts import LocalRepoSource, TaskSpec, TaskStatus
from codefactory.core import Settings
from codefactory.repo import repo_source_for
from codefactory.runner import build_task_runner
from codefactory.sandbox import DockerSandboxProvider

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "evals" / "fixtures" / "python-cli"


class Timings:
    def __init__(self) -> None:
        self.stages: dict[str, float] = {}
        self.commands: list[float] = []

    def add(self, stage: str, seconds: float) -> None:
        self.stages[stage] = self.stages.get(stage, 0.0) + seconds


def timed_provider(timings: Timings) -> DockerSandboxProvider:
    provider = DockerSandboxProvider(extra_hosts={"host.docker.internal": "host-gateway"})
    for name in ("create", "wait_ready", "destroy"):
        inner = getattr(provider, name)

        async def call(*args: Any, _inner: Any = inner, _name: str = name, **kwargs: Any) -> Any:
            began = time.perf_counter()
            try:
                return await _inner(*args, **kwargs)
            finally:
                timings.add(_name, time.perf_counter() - began)

        setattr(provider, name, call)
    return provider


async def one_run(work: Path, timings: Timings, port: int) -> None:
    repo = work / "repo"
    shutil.copytree(FIXTURE, repo)
    settings = Settings(artifacts_dir=work / "runs", profiles_dir=ROOT / "profiles")
    os.environ["CF_MOCK_MODEL_URL"] = f"http://host.docker.internal:{port}"
    os.environ["CF_MOCK_MODEL_KEY"] = "mock-key"

    inner_command = engine_module.run_command

    def run_command(*args: Any, **kwargs: Any) -> Any:
        began = time.perf_counter()
        try:
            return inner_command(*args, **kwargs)
        finally:
            timings.commands.append(time.perf_counter() - began)

    engine_module.run_command = run_command
    try:
        runner = build_task_runner(
            settings,
            console=False,
            sandboxes=timed_provider(timings),
            repo_sources=repo_source_for,
            owner=f"bench-{secrets.token_hex(4)}",
        )
        spec = TaskSpec(
            id="basic",  # the scripted model picks its script from the task id
            prompt="Add a HELLO.md file with a greeting.",
            repo=LocalRepoSource(path=str(repo)),
            profile="mock",
            checks=["test -f HELLO.md", "grep -q hello HELLO.md", "test -f ledger/cli.py"],
        )
        began = time.perf_counter()
        result = await asyncio.wait_for(runner.run(spec), 300)
        timings.add("total", time.perf_counter() - began)
    finally:
        engine_module.run_command = inner_command
    if result.status is not TaskStatus.succeeded:
        raise SystemExit(f"the run did not succeed: {result.status} {result.error}")


async def measure(runs: int, warmups: int) -> dict[str, list[float]]:
    server, port = mock_model.start()
    samples: dict[str, list[float]] = {}
    try:
        for n in range(warmups + runs):
            timings = Timings()
            with tempfile.TemporaryDirectory(prefix="cf-bench-") as tmp:
                await one_run(Path(tmp), timings, port)
            if n < warmups:
                continue
            row = {
                **timings.stages,
                "commands_s": sum(timings.commands),
                "commands_n": float(len(timings.commands)),
            }
            for key, value in row.items():
                samples.setdefault(key, []).append(round(value, 4))
            print(
                f"run {n - warmups + 1}/{runs}: total {row['total']:.2f}s, "
                f"{int(row['commands_n'])} commands {row['commands_s']:.2f}s",
                file=sys.stderr,
            )
    finally:
        server.shutdown()
    return samples


def table(before: dict[str, list[float]], after: dict[str, list[float]] | None = None) -> str:
    head = (
        "| What (median seconds) | Before | After | Change |\n|---|---|---|---|"
        if after
        else ("| What | Median | Min | Max |\n|---|---|---|---|")
    )
    rows = [head]
    for key in ("total", "create", "wait_ready", "commands_s", "commands_n", "destroy"):
        if key not in before:
            continue
        old = statistics.median(before[key])
        if after is None:
            rows.append(f"| {key} | {old:.2f} | {min(before[key]):.2f} | {max(before[key]):.2f} |")
        else:
            new = statistics.median(after[key])
            change = f"{(new - old) / old:+.0%}" if old else "–"
            rows.append(f"| {key} | {old:.2f} | {new:.2f} | {change} |")
    return "\n".join(rows)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=10)
    parser.add_argument("--warmups", type=int, default=1)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--compare", type=Path, nargs=2, metavar=("BEFORE", "AFTER"))
    args = parser.parse_args()
    if args.compare:
        before, after = (json.loads(path.read_text()) for path in args.compare)
        print(table(before, after))
        return
    samples = asyncio.run(measure(args.runs, args.warmups))
    if args.out:
        args.out.write_text(json.dumps(samples, indent=1))
    print(table(samples))


if __name__ == "__main__":
    main()
