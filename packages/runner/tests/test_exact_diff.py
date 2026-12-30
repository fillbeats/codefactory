"""The saved change is, letter by letter, what the agent wrote: the agent-server decodes a command's output in pieces of
8 KB, and every letter of several bytes that lay across two of them was lost."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from codefactory.agent.testing import LocalAgentWorkspace
from codefactory.runner.workspace_ops import DIFF_MAX_BYTES, apply_previous_work, collect_diff

TEXT = "விலை ₹1,200 — ரூபாய் ─── ✓ 🙂\n"


def git(ws: LocalAgentWorkspace, *args: str) -> str:
    where = ws.local_path(ws.workdir)
    return subprocess.run(  # noqa: S603
        ["git", *args],  # noqa: S607
        cwd=where,
        capture_output=True,
        check=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def ws(tmp_path: Path) -> LocalAgentWorkspace:
    made = LocalAgentWorkspace(tmp_path / "sbx")
    git(made, "init", "-q", "-b", "main")
    git(made, "config", "user.name", "t")
    git(made, "config", "user.email", "t@example.com")
    (made.local_path(made.workdir) / "prices.txt").write_text(TEXT * 400, encoding="utf-8")
    git(made, "add", "-A")
    git(made, "commit", "-q", "-m", "start")
    return made


async def test_every_letter_of_a_change_is_kept_and_it_applies_again(ws: LocalAgentWorkspace) -> None:
    base, folder = git(ws, "rev-parse", "HEAD"), ws.local_path(ws.workdir)
    changed = "".join(f"{n} {TEXT}" if n % 3 == 0 else TEXT for n in range(400))
    (folder / "prices.txt").write_text(changed, encoding="utf-8")
    (folder / "new.txt").write_text(TEXT * 900, encoding="utf-8")

    diff = await collect_diff(ws, base)

    assert "\ufffd" not in diff.patch
    assert not diff.truncated
    git(ws, "reset", "-q", "--hard", base)
    applied = await apply_previous_work(ws, diff.patch)
    assert applied is not None and sorted(applied.files) == ["new.txt", "prices.txt"]
    assert (folder / "prices.txt").read_text(encoding="utf-8") == changed
    assert (folder / "new.txt").read_text(encoding="utf-8") == TEXT * 900


async def test_every_name_in_a_long_list_of_files_is_right(ws: LocalAgentWorkspace) -> None:
    base, folder = git(ws, "rev-parse", "HEAD"), ws.local_path(ws.workdir)
    names = sorted(f"விலைப்பட்டியல்-{n:03}.txt" for n in range(400))
    for name in names:
        (folder / name).write_text("x\n")
    diff = await collect_diff(ws, base)
    assert sorted(diff.stats.files) == names
    git(ws, "reset", "-q", "--hard", base)
    applied = await apply_previous_work(ws, diff.patch)
    assert applied is not None and sorted(applied.files) == names


async def test_lines_that_end_as_on_windows_are_kept(ws: LocalAgentWorkspace) -> None:
    base, folder = git(ws, "rev-parse", "HEAD"), ws.local_path(ws.workdir)
    (folder / "w.txt").write_bytes(b"one\r\ntwo\r\n")
    diff = await collect_diff(ws, base)
    git(ws, "reset", "-q", "--hard", base)
    assert await apply_previous_work(ws, diff.patch) is not None
    assert (folder / "w.txt").read_bytes() == b"one\r\ntwo\r\n"


async def test_a_change_in_another_encoding_is_shown_but_never_applied_wrongly(ws: LocalAgentWorkspace) -> None:
    """A file in Latin-1: its letters cannot be in the saved text. Applied again, they were other letters."""
    base, folder = git(ws, "rev-parse", "HEAD"), ws.local_path(ws.workdir)
    (folder / "old.txt").write_bytes("café\n".encode("latin-1"))
    diff = await collect_diff(ws, base)
    assert diff.stats.files == ["old.txt"] and "+caf\ufffd" in diff.patch
    git(ws, "reset", "-q", "--hard", base)
    assert await apply_previous_work(ws, diff.patch) is None
    assert not (folder / "old.txt").exists()


async def test_the_character_for_a_lost_letter_may_itself_be_in_a_change(ws: LocalAgentWorkspace) -> None:
    base, folder = git(ws, "rev-parse", "HEAD"), ws.local_path(ws.workdir)
    text = 'LOST = "\ufffd"\nCUT = "…[diff truncated]"\nOTHER = "…[not UTF-8]"\n'
    (folder / "lost.py").write_text(text, encoding="utf-8")
    diff = await collect_diff(ws, base)
    git(ws, "reset", "-q", "--hard", base)
    assert await apply_previous_work(ws, diff.patch) is not None
    assert (folder / "lost.py").read_text(encoding="utf-8") == text


async def test_a_change_that_is_too_large_is_cut_between_letters(ws: LocalAgentWorkspace) -> None:
    base, folder = git(ws, "rev-parse", "HEAD"), ws.local_path(ws.workdir)
    (folder / "large.txt").write_text(TEXT * (DIFF_MAX_BYTES // len(TEXT.encode()) + 100), encoding="utf-8")
    diff = await collect_diff(ws, base)
    assert diff.truncated and diff.stats.files == ["large.txt"]
    assert "\ufffd" not in diff.patch and diff.patch.endswith("…[diff truncated]\n")
    assert await apply_previous_work(ws, diff.patch) is None
