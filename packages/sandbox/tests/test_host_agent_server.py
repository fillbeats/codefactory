"""The agent-server directly on a user's computer: a ``.env`` in their home never reaches what the agent runs."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

LIBRARY = """
from dotenv import load_dotenv
import dotenv, dotenv.main
load_dotenv()
dotenv.load_dotenv(override=True)
dotenv.main.load_dotenv()
"""
PROGRAM = """
import json, os, sys
from codefactory.sandbox.host_agent_server import _only_when_named
if sys.argv[1] == "ours":
    _only_when_named()
import library
found = os.environ.get("BANK_TOKEN")
from dotenv import load_dotenv
load_dotenv(sys.argv[2])
print(json.dumps({"by itself": found, "named": os.environ.get("NAMED")}))
"""


def run(tmp_path: Path, how: str) -> dict[str, str | None]:
    installed = tmp_path / "home" / ".local" / "share" / "tools" / "codefactory"
    installed.mkdir(parents=True, exist_ok=True)
    (tmp_path / "home" / ".env").write_text("BANK_TOKEN=secret-of-the-user\n")
    (installed / "library.py").write_text(LIBRARY)
    (installed / "program.py").write_text(PROGRAM)  # with ``-c``, dotenv looks from the current folder instead
    named = tmp_path / "named.env"
    named.write_text("NAMED=yes\n")
    env = {k: v for k, v in os.environ.items() if k not in ("BANK_TOKEN", "NAMED", "PYTHON_DOTENV_DISABLED")}
    done = subprocess.run(  # noqa: S603 - this test's own program
        [sys.executable, str(installed / "program.py"), how, str(named)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return json.loads(done.stdout)


def test_a_library_does_not_find_the_users_env_file_by_itself(tmp_path: Path) -> None:
    assert run(tmp_path, "plain") == {"by itself": "secret-of-the-user", "named": "yes"}  # what it would do
    assert run(tmp_path, "ours") == {"by itself": None, "named": "yes"}
