from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from .gateway_env import Env, open_env


@pytest.fixture
async def env(tmp_path: Path) -> AsyncIterator[Env]:
    async with open_env(tmp_path) as opened:
        yield opened
