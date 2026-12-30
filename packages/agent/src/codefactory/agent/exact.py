"""What a command in the sandbox writes, byte for byte.

``AgentWorkspace.execute`` gives a command's output as text, and that text is not exact: the agent-server decodes every
piece of at most 8 KB that it reads by itself, so a letter of several bytes (₹, é, ─, every Tamil letter) that lies
across two pieces becomes one or more ``U+FFFD``. Good enough for the output of a check. Not for a change that is
shown, saved and applied again, nor for a file that is read on from where the last look ended. ``read_exactly`` sends
the output through ``base64``, which is all ASCII."""

from __future__ import annotations

import base64
import binascii
import codecs
import re
from dataclasses import dataclass

from codefactory.agent.types import AgentWorkspace
from codefactory.core import AgentError

_ENDED = re.compile(r"cf-exit:(\d{1,3})\s*\Z")


@dataclass(frozen=True, slots=True)
class ExactOutput:
    exit_code: int | None
    """None: it ran out of time."""
    data: bytes
    cut: bool
    """There was more than ``max_bytes``: this is the beginning."""

    @property
    def ok(self) -> bool:
        return self.exit_code == 0

    def text(self) -> tuple[str, bool]:
        """As text, and whether all of it was UTF-8 (what is not is ``U+FFFD``). A letter that the cut went through is
        left out."""
        try:
            return codecs.getincrementaldecoder("utf-8")("strict").decode(self.data, final=not self.cut), True
        except UnicodeDecodeError:
            return self.data.decode("utf-8", errors="replace"), False


async def read_exactly(
    ws: AgentWorkspace, command: str, *, max_bytes: int, cwd: str | None = None, timeout_s: float = 600
) -> ExactOutput:
    """The standard output of ``command`` (complete shell commands: it goes between braces), at most ``max_bytes`` of
    it. ``execute`` keeps 7 MB of an output: ``max_bytes`` up to 5 MB fits."""
    # How it ended goes to stderr, after everything the command says there; a pipe has only the last one's exit code.
    reported = f"{{ {{ {command}\n}}; printf '\\ncf-exit:%s\\n' \"$?\" >&2; }}"
    r = await ws.execute(f"{reported} | head -c {max_bytes + 1} | base64 | tr -d '\\n'", cwd=cwd, timeout_s=timeout_s)
    if r.timed_out:
        return ExactOutput(exit_code=None, data=b"", cut=False)
    if r.exit_code != 0:
        return ExactOutput(exit_code=r.exit_code if r.exit_code is not None else -1, data=b"", cut=False)
    try:
        data = base64.b64decode(r.stdout.strip().encode("ascii"), validate=True)
    except (binascii.Error, UnicodeEncodeError) as error:
        raise AgentError("sandbox_output_unreadable", "The sandbox's answer could not be read.") from error
    if len(data) > max_bytes:  # the command may have been ended by the closed pipe: what there is of it is right
        return ExactOutput(exit_code=0, data=data[:max_bytes], cut=True)
    ended = _ENDED.search(r.stderr)
    return ExactOutput(exit_code=int(ended[1]) if ended else -1, data=data, cut=False)
