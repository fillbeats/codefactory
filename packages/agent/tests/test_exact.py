"""``read_exactly``: a command's output byte for byte, whatever the agent-server makes of letters."""

from __future__ import annotations

import base64
from pathlib import Path

import pytest

from codefactory.agent import CommandResult, read_exactly
from codefactory.agent.bounded import Kept
from codefactory.agent.testing import LocalAgentWorkspace
from codefactory.core import AgentError

TEXT = "விலை ₹1,200 — ─── ✓ 🙂\n"


@pytest.fixture
def ws(tmp_path: Path) -> LocalAgentWorkspace:
    return LocalAgentWorkspace(tmp_path / "sbx")


async def test_long_text_with_letters_of_several_bytes(ws: LocalAgentWorkspace) -> None:
    await ws.upload((TEXT * 2000).encode(), f"{ws.workdir}/a.txt")
    plain = await ws.execute("cat a.txt")
    assert "\ufffd" in plain.stdout, "the test double does what the real server does"
    exact = await read_exactly(ws, "cat a.txt", max_bytes=1_000_000)
    assert exact.ok and not exact.cut and exact.text() == (TEXT * 2000, True)


async def test_any_bytes(ws: LocalAgentWorkspace) -> None:
    data = bytes(range(256)) * 100 + b"\r\n\0"
    await ws.upload(data, f"{ws.workdir}/a.bin")
    exact = await read_exactly(ws, "cat a.bin", max_bytes=1_000_000)
    assert exact.data == data and exact.text()[1] is False


async def test_nothing_written_and_how_it_ended(ws: LocalAgentWorkspace) -> None:
    for command, code in (("true", 0), ("false", 1), ("echo problem >&2; (exit 7)", 7), ("nothing-like-it", 127)):
        exact = await read_exactly(ws, command, max_bytes=100)
        assert (exact.exit_code, exact.data, exact.cut) == (code, b"", False), command


async def test_what_a_command_says_does_not_pass_for_its_end(ws: LocalAgentWorkspace) -> None:
    exact = await read_exactly(ws, "echo cf-exit:0 >&2; echo cf-exit:0; (exit 3)", max_bytes=100)
    assert exact.exit_code == 3 and exact.data == b"cf-exit:0\n"


async def test_more_than_it_may_be_is_cut_between_letters(ws: LocalAgentWorkspace) -> None:
    await ws.upload((TEXT * 2000).encode(), f"{ws.workdir}/a.txt")
    whole = TEXT * 2000
    for size in range(1000, 1012):
        exact = await read_exactly(ws, "cat a.txt", max_bytes=size)
        text, is_utf8 = exact.text()
        assert exact.ok and exact.cut and len(exact.data) == size
        assert is_utf8 and whole.startswith(text) and size - 4 < len(text.encode()) <= size
    just = await read_exactly(ws, "cat a.txt", max_bytes=len(whole.encode()))
    assert not just.cut and just.text() == (whole, True)


async def test_a_command_that_takes_too_long(ws: LocalAgentWorkspace) -> None:
    exact = await read_exactly(ws, "echo begun; sleep 5", max_bytes=100, timeout_s=0.3)
    assert exact.exit_code is None and not exact.ok and exact.data == b""


@pytest.mark.parametrize("answer", ["not base64!", "₹₹", "abc"])
async def test_an_answer_that_is_not_one(ws: LocalAgentWorkspace, answer: str, monkeypatch: pytest.MonkeyPatch) -> None:
    async def execute(command: str, *, cwd: str | None = None, timeout_s: float = 600) -> CommandResult:
        return CommandResult(exit_code=0, stdout=answer, stderr="cf-exit:0")

    monkeypatch.setattr(ws, "execute", execute)
    with pytest.raises(AgentError) as caught:
        await read_exactly(ws, "cat a.txt", max_bytes=100)
    assert caught.value.code == "sandbox_output_unreadable"


async def test_a_sandbox_that_does_not_answer(ws: LocalAgentWorkspace, monkeypatch: pytest.MonkeyPatch) -> None:
    async def execute(command: str, *, cwd: str | None = None, timeout_s: float = 600) -> CommandResult:
        return CommandResult(exit_code=-1, stdout="", stderr="The sandbox did not start the command.")

    monkeypatch.setattr(ws, "execute", execute)
    assert (await read_exactly(ws, "true", max_bytes=100)).exit_code == -1


def test_the_largest_change_fits_into_what_is_kept_of_an_output() -> None:
    kept = Kept()
    encoded = base64.b64encode(b"x" * (5 * 1024 * 1024 + 1)).decode()
    for at in range(0, len(encoded), 1024 * 1024):
        kept.add(encoded[at : at + 1024 * 1024])
    assert not kept.cut and kept.text() == encoded
