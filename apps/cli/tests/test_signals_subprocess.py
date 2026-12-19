"""Real Ctrl-C (SIGINT) against a real `cf run` process, with fake services behind it."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")


def start_cf(tmp: Path, mode: str) -> tuple[subprocess.Popen[str], Path]:
    state = tmp / "sandboxes.log"
    env = {
        **os.environ,
        "CF_CLI_SERVICES": "codefactory.cli.testing:services_from_env",
        "CF_FAKE_RUN": mode,
        "CF_FAKE_STATE": str(state),
        "PYTHONUNBUFFERED": "1",
    }
    process = subprocess.Popen(  # noqa: S603  (our own interpreter and module)
        [sys.executable, "-m", "codefactory.cli", "run", "--repo", str(tmp), "--task", "do it"],
        cwd=tmp,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert process.stderr is not None
    line = process.stderr.readline()  # "Task <id> · profile …" means the handler is installed and the run started
    assert line.startswith("Task "), line
    time.sleep(0.2)
    return process, state


def test_one_ctrl_c_cancels_cleanly(tmp_path: Path) -> None:
    process, state = start_cf(tmp_path, "hang")
    process.send_signal(signal.SIGINT)
    out, err = process.communicate(timeout=10)
    assert process.returncode == 130, err
    assert "Stopping" in err
    assert "Result: cancelled" in out
    assert "destroyed sb-1" in state.read_text()


def test_second_ctrl_c_exits_and_still_destroys_the_sandbox(tmp_path: Path) -> None:
    process, state = start_cf(tmp_path, "stuck")
    process.send_signal(signal.SIGINT)
    time.sleep(0.3)
    started = time.monotonic()
    process.send_signal(signal.SIGINT)
    _out, err = process.communicate(timeout=10)
    assert process.returncode == 130, err
    assert time.monotonic() - started < 5
    assert "Exiting now" in err
    assert "destroyed sb-1" in state.read_text()
