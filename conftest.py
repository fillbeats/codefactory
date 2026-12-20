"""Test isolation for the whole workspace: tests never read a developer's local ``.env`` or ``CF_*`` variables.

``Settings`` and ``lookup_env`` read ``.env`` from the current directory. A real ``.env`` in the repository root
(local runs, see docs/RUNNING.md) would otherwise configure the broker, Vizhi and the database for every test, so
each test starts in an empty temporary directory. Tests that exercise ``.env`` handling write their own there.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _no_local_env(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    monkeypatch.chdir(tmp_path_factory.mktemp("cwd"))
    for name in [n for n in os.environ if n.startswith("CF_")]:
        monkeypatch.delenv(name)
    if Path(".env").exists():  # an empty fresh directory, by construction
        raise RuntimeError("test isolation failed: .env in the test directory")
