"""cf-attack (D-48): the tool the agent attacks its own server with. It must find each hole that is there, name what
does it, and find nothing in a server that holds up. Small servers of our own on localhost; no Docker."""

from __future__ import annotations

import asyncio
import json
import shutil
import socket
import sys
from pathlib import Path

import pytest

TOOL = Path(__file__).parents[3] / "sandbox-image" / "attack" / "cf-attack.mjs"
pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="cf-attack runs on Node")

LOGIN = json.dumps({"name": "ann", "password": "right"})

SERVER = Path(__file__).with_name("attack_server.mjs")

# One thread, one client at a time, as Python's HTTPServer is.
ONE_AT_A_TIME = """
import http.server, os
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.send_header("content-length", "2"); self.end_headers(); self.wfile.write(b"ok")
    def log_message(self, *a): pass
http.server.HTTPServer(("127.0.0.1", int(os.environ["PORT"])), H).serve_forever()
"""


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


async def attack(*args: str, cwd: Path) -> tuple[int, str]:
    process = await asyncio.create_subprocess_exec(
        "node", str(TOOL), *args, cwd=cwd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    output, _ = await asyncio.wait_for(process.communicate(), 170)
    assert process.returncode is not None
    return process.returncode, output.decode()


async def attack_server(folder: Path, hole: str) -> tuple[int, str]:
    port = free_port()
    shutil.copy(SERVER, folder / "server.mjs")
    return await attack(
        str(port),
        *("--login", f"POST /login {LOGIN}"),
        *("--request", 'POST /notes {"title": "a"}'),
        *("--ws", "/ws", "--say", '{"type": "hello"}', "--cwd", str(folder)),
        *("--", f"HOLE='{hole}' node server.mjs"),
        cwd=folder,
    )


STOPS = "PROBLEM  ONE ATTACK STOPS THE SERVER for everyone"
# hole → what the report says, and the attack it names
HOLES = {
    "an address that is no URL": (f"{STOPS}: TypeError: Invalid URL", "- GET //"),
    "a refused socket without a handler": (STOPS, "an upgrade on another path, then a reset"),
    "a crash on a message": (STOPS, "the message null before any sign-in"),
    "a file by its path": ("PROBLEM  A file outside the app can be read", "GET /files/"),
    "wrong types": ("PROBLEM  Wrong input is answered with 500", "POST /notes with title = null"),
    "a message of any size": ("PROBLEM  The WebSocket takes a message of 200 MB", "/ws"),
    "any website": ("LOOK AT  The WebSocket takes connections from pages of any website", "https://attacker.example"),
}


async def test_it_finds_each_hole_and_nothing_else(tmp_path: Path) -> None:
    names = ["", *HOLES]
    folders = [tmp_path / str(i) for i in range(len(names))]
    for folder in folders:
        folder.mkdir()
    results = await asyncio.gather(*(attack_server(f, n) for f, n in zip(folders, names, strict=True)))
    code, output = results[0]
    assert code == 0 and "0 problems\n" in output and "LOOK AT" not in output, output
    for hole, (code, output) in zip(names[1:], results[1:], strict=True):
        title, case = HOLES[hole]
        assert title in output and case in output, f"{hole}:\n{output}"
        assert code == (1 if title.startswith("PROBLEM") else 0), f"{hole}: exit {code}"
    assert "An answer shows a stack trace" in results[names.index("wrong types")][1]


@pytest.mark.skipif(sys.platform != "linux", reason="reads memory from /proc and uses addresses of 127.0.0.0/8")
async def test_on_linux_it_also_sees_memory_and_guesses(tmp_path: Path) -> None:
    folders = [tmp_path / name for name in ("size", "guesses")]
    for folder in folders:
        folder.mkdir()
    size, guesses = await asyncio.gather(
        attack_server(folders[0], "any size"), attack_server(folders[1], "endless guesses")
    )
    assert "keeps whatever it is sent in memory" in size[1], size[1]
    assert "Passwords can be guessed without end" in guesses[1], guesses[1]


async def test_one_slow_client_is_enough_for_a_server_that_serves_one_at_a_time(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text(ONE_AT_A_TIME)
    code, output = await attack(str(free_port()), "--", sys.executable, "app.py", cwd=tmp_path)
    assert code == 1 and "SLOW CLIENTS KEEP THE SERVER from answering" in output, output


async def test_a_private_file_that_is_served_is_found(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("API_KEY=0123456789abcdef\n")
    port = str(free_port())
    command = (sys.executable, "-m", "http.server", port, "--bind", "127.0.0.1")
    code, output = await attack(port, "--", *command, cwd=tmp_path)
    assert code == 1 and "Anyone can read a private file of the project\n  - GET /.env" in output, output
    assert "0123456789" not in output, "the report itself gives nothing away"


async def test_wrong_use_says_what_to_do(tmp_path: Path) -> None:
    shutil.copy(SERVER, tmp_path / "server.mjs")
    port = str(free_port())
    for args, words in (
        ([], "which port"),
        ([port], "give the command that starts the app"),
        ([port, "--", "node -e 'console.log(\"no such file\"); process.exit(1)'"], "no such file"),
        ([port, "--request", "notes", "--", "true"], "cannot read"),
        (
            [port, "--login", 'POST /login {"name": "ann", "password": "no"}', "--", "node server.mjs"],
            "did not sign in",
        ),
    ):
        code, output = await attack(*args, cwd=tmp_path)
        assert code == 2 and words in output, f"{args}: {code} {output}"
