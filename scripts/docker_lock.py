"""Run a command while holding the machine-wide Docker test lock.

Docker Desktop here has about 8 GB of memory and each sandbox reserves 4 GB, so only one Docker test run may go at a
time across all sessions and worktrees. Usage::

    uv run python scripts/docker_lock.py make test-docker
    uv run python scripts/docker_lock.py uv run pytest -m docker packages/store

Waits (printing once) while another holder runs. The lock is a directory, so it works without flock(1).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

LOCK = Path(os.environ.get("CF_DOCKER_LOCK", "/tmp/codefactory-docker-test.lock"))  # noqa: S108 - a shared lock by design
STALE_S = 45 * 60


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    announced = False
    while True:
        try:
            LOCK.mkdir()
            (LOCK / "owner").write_text(f"{os.getpid()} {' '.join(argv)}\n")
            break
        except FileExistsError:
            try:
                age = time.time() - LOCK.stat().st_mtime
            except FileNotFoundError:
                continue
            if age > STALE_S:
                shutil.rmtree(LOCK, ignore_errors=True)
                continue
            if not announced:
                owner = (LOCK / "owner").read_text().strip() if (LOCK / "owner").exists() else "?"
                print(f"docker_lock: waiting for {owner}", file=sys.stderr, flush=True)
                announced = True
            time.sleep(5)
    try:
        return subprocess.call(argv)  # noqa: S603 - the caller's own command
    finally:
        shutil.rmtree(LOCK, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
