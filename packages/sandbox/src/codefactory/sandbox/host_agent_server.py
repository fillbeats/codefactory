"""``python -m codefactory.sandbox.host_agent_server``: the agent-server for a task directly on a user's computer.

It is ``python -m openhands.agent_server`` with one thing turned off. Libraries it uses call ``load_dotenv()`` when
they are imported. That looks for a file named ``.env`` in every folder above the one they are installed in, up to the
user's home, and puts what is in it into the environment, where everything the agent runs could read it. It is turned
off in this process and not with ``PYTHON_DOTENV_DISABLED``: the task's own programs would inherit that, and a project
that reads its own ``.env`` would stop working.
"""

from __future__ import annotations

import runpy
from typing import Any


def _only_when_named() -> None:
    """``load_dotenv`` for a file that is named, as before; without one it finds nothing."""
    try:
        import dotenv
        from dotenv import main
    except ImportError:
        return
    load = main.load_dotenv

    def load_dotenv(dotenv_path: Any = None, stream: Any = None, *args: Any, **kwargs: Any) -> bool:
        if dotenv_path is None and stream is None:
            return False
        return load(dotenv_path, stream, *args, **kwargs)

    main.load_dotenv = dotenv.load_dotenv = load_dotenv


if __name__ == "__main__":
    _only_when_named()
    runpy.run_module("openhands.agent_server", run_name="__main__", alter_sys=True)
