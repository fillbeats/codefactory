"""The runner end to end with WS-2's DockerSandboxProvider and LocalRepoSource, the real engine and sandbox image,
real git, and the scripted model (no Vizhi). Needs ``sandbox-image/build.sh`` to have been run (M7).

The scripted model runs on the host; the sandbox reaches it at ``host.docker.internal`` (mapped explicitly for Linux).
"""

from __future__ import annotations

import asyncio
import resource
import secrets
import shutil
import sys
import time
from pathlib import Path

import pytest

from codefactory.agent import mock_model as mock_llm
from codefactory.contracts import LocalRepoSource, RunResult, TaskSpec, TaskStatus
from codefactory.core import Settings
from codefactory.repo import repo_source_for
from codefactory.runner import build_task_runner
from codefactory.sandbox import DockerSandboxProvider

pytestmark = pytest.mark.docker

ROOT = Path(__file__).resolve().parents[3]
FIXTURE = ROOT / "evals" / "fixtures" / "python-cli"


async def run_basic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, checks: list[str], *, disk_mb: int = 20480
) -> RunResult:
    """The scripted task (adds HELLO.md) in a real sandbox, with ``checks``. No sandbox may be left."""
    repo = tmp_path / "repo"
    repo.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(FIXTURE, repo)  # no .git: the repo source initialises one in the sandbox
    owner = f"test-{secrets.token_hex(4)}"
    provider = DockerSandboxProvider(extra_hosts={"host.docker.internal": "host-gateway"})
    server, port = mock_llm.start()
    try:
        monkeypatch.setenv("CF_MOCK_MODEL_URL", f"http://host.docker.internal:{port}")
        monkeypatch.setenv("CF_MOCK_MODEL_KEY", "mock-key")
        settings = Settings(artifacts_dir=tmp_path / "runs", profiles_dir=ROOT / "profiles", sandbox_disk_mb=disk_mb)
        runner = build_task_runner(
            settings, console=False, sandboxes=provider, repo_sources=repo_source_for, owner=owner
        )
        spec = TaskSpec(
            id="basic",  # the scripted model picks its script from the task id in X-Vizhi-Tags
            prompt="Add a HELLO.md file with a greeting.",
            repo=LocalRepoSource(path=str(repo)),
            profile="mock",
            checks=checks,
        )
        result = await asyncio.wait_for(runner.run(spec), 300)
    finally:
        server.shutdown()
    assert await provider.list(owner=owner) == []
    assert not (repo / "HELLO.md").exists()  # the agent worked on a copy inside the sandbox, never on the host
    return result


async def test_runner_end_to_end_with_the_real_agent_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    result = await run_basic(
        tmp_path, monkeypatch, ["test -f HELLO.md", "grep -q hello HELLO.md", "test -f ledger/cli.py"]
    )
    assert result.status is TaskStatus.succeeded, (result.error, result.checks)
    assert result.diff_stats is not None and result.diff_stats.files == ["HELLO.md"]
    assert result.metrics.iterations == 3
    assert [c.passed for c in result.checks] == [True, True, True]
    d = tmp_path / "runs" / "basic"
    assert "+hello from the agent" in (d / "diff.patch").read_text()
    assert (d / "raw-events.jsonl").stat().st_size > 0


async def test_a_check_that_prints_without_measure_costs_this_process_little(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    flood = "yes 0123456789012345678901234567890123456789 | head -c 150000000; echo THE END; exit 3"
    # A plain run first: it loads the agent's SDK, which is most of what a first run takes.
    await run_basic(tmp_path / "plain", monkeypatch, ["test -f HELLO.md"])
    before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    result = await run_basic(tmp_path / "flood", monkeypatch, ["test -f HELLO.md", flood])
    grown = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - before
    grown_mb = grown / (1024 * 1024 if sys.platform == "darwin" else 1024)
    print(f"150 MB of output took {grown_mb:.0f} MB in this process")
    assert [c.exit_code for c in result.checks] == [0, 3], "it ran to its end, and its exit code is true"
    assert result.checks[1].output_tail.rstrip().endswith("THE END")
    assert (tmp_path / "flood" / "runs" / "basic" / "checks" / "2.log").stat().st_size < 8 * 1024 * 1024
    assert grown_mb < 100, f"150 MB of output took {grown_mb:.0f} MB here"


async def test_a_check_that_kills_its_sandbox_ends_the_run_with_a_clear_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = time.monotonic()
    result = await run_basic(tmp_path, monkeypatch, ["kill -9 -1"])
    assert time.monotonic() - started < 120
    assert result.status is TaskStatus.failed
    assert result.error is not None and result.error.code == "checks_failed"
    assert [(c.passed, c.output_tail) for c in result.checks] == [
        (False, "The sandbox stopped answering while the command ran.")
    ]


async def test_a_check_that_fills_the_disk_is_stopped_and_the_disk_is_free_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D-46. One file over the limit fails at once (exit code 0 of the first command says so); many smaller ones are
    found by measuring."""
    fill = "for n in 1 2 3; do fallocate -l 400M /tmp/fill$n; done; sleep 120"
    started = time.monotonic()
    result = await run_basic(tmp_path, monkeypatch, ["! fallocate -l 1100M /tmp/one", fill], disk_mb=1024)
    assert time.monotonic() - started < 75, "stopped long before the check would have ended"
    assert result.checks[0].passed
    assert result.status is TaskStatus.failed
    assert result.error is not None and result.error.code == "sandbox_disk_limit", result.error
