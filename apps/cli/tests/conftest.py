from __future__ import annotations

from pathlib import Path

import pytest

from codefactory.cli.testing import Captured

ENV_NAMES = ["CF_VIZHI_BASE_URL", "CF_VIZHI_API_KEY", "CF_CLI_SERVICES", "CF_FAKE_RUN", "CF_FAKE_STATE"]


@pytest.fixture
def captured() -> Captured:
    return Captured()


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    for name in ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)  # no developer .env, profiles or evals leak into tests
    return tmp_path
