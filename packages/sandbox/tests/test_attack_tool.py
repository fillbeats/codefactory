"""cf-attack (D-48): the tool the agent attacks its own server with. It must find each hole that is there, name what
does it, and find nothing in a server that holds up. Small servers of our own on localhost; no Docker."""

from __future__ import annotations

import asyncio
import base64
import json
import shutil
import socket
import sys
import zipfile
from pathlib import Path

import pytest

TOOL = Path(__file__).parents[3] / "sandbox-image" / "attack" / "cf-attack.mjs"
pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="cf-attack runs on Node")

LOGIN = json.dumps({"name": "ann", "password": "right"})
KEY = "sk_live_0123456789abcdef0123456789abcdef"

SERVER = Path(__file__).with_name("attack_server.mjs")
SITE = Path(__file__).with_name("attack_site.mjs")
KEYS = Path(__file__).with_name("attack_keys.mjs")
TALK = Path(__file__).with_name("attack_talk.mjs")
FILES = Path(__file__).with_name("attack_files.py")
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)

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


class Theirs:
    """A program of the user, with their data in it, that needs a while for its first answer."""

    def __init__(self) -> None:
        self.asked: list[str] = []

    async def __call__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if line := await reader.readline():
            self.asked.append(line.decode())
            await asyncio.sleep(2.5 if len(self.asked) == 1 else 0)
            writer.write(b"HTTP/1.1 200 OK\r\ncontent-length: 0\r\nconnection: close\r\n\r\n")
        writer.close()


@pytest.mark.parametrize("host", ["127.0.0.1", "::1"])
async def test_on_a_users_computer_only_what_it_started_is_attacked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    """In host mode port 3000 may be the user's own program: a slow one was taken for a free port, and then attacked."""
    monkeypatch.setenv("CF_ON_USERS_COMPUTER", "1")
    theirs = Theirs()
    async with await asyncio.start_server(theirs, host, 0) as server:
        port = str(server.sockets[0].getsockname()[1])
        for command in ([], ["--", "node", "-e", f"require('http').createServer().listen({port}, '127.0.0.1')"]):
            code, said = await attack(port, "--request", 'POST /pay {"amount": 1}', *command, cwd=tmp_path)
            assert code == 2 and "may be the user's own" in said
    assert not theirs.asked, "it was asked nothing at all"


async def test_what_took_the_port_while_the_app_started_is_not_attacked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CF_ON_USERS_COMPUTER", "1")
    theirs, port = Theirs(), free_port()
    started = tmp_path / "started"
    attacking = asyncio.create_task(attack(str(port), "--", f"touch {started}; exec sleep 60", cwd=tmp_path))
    async with asyncio.timeout(20):
        while not started.exists():  # noqa: ASYNC110 - another program makes it
            await asyncio.sleep(0.02)
    async with await asyncio.start_server(theirs, "127.0.0.1", port):
        code, said = await attacking
    assert code == 2 and "not started by this command" in said
    assert all(line.startswith("GET / ") for line in theirs.asked), "asked whether it is there, no more"


async def test_an_app_on_localhost_may_be_on_ipv6_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """As Node's and Vite's "localhost" is on a Mac."""
    monkeypatch.setenv("CF_ON_USERS_COMPUTER", "1")
    app = "require('http').createServer((q, a) => a.end('ok')).listen(process.env.PORT, '::1')"
    code, said = await attack(str(free_port()), "--", "node", "-e", app, cwd=tmp_path)
    assert code == 0 and " 0 problems" in said, said


async def attack_server(folder: Path, hole: str) -> tuple[int, str]:
    port = free_port()
    shutil.copy(SERVER, folder / "server.mjs")
    return await attack(
        str(port),
        *("--login", f"POST /login {LOGIN}"),
        *("--other", 'POST /login {"name": "bob", "password": "right as well"}'),
        *("--request", "POST /logout"),  # first: whatever comes after it needs a new sign-in
        *("--request", 'POST /notes {"title": "a"}'),
        *("--request", "GET /notes/$ID", "--request", "DELETE /notes/$ID"),
        *("--request", 'POST /signup {"name": "$RANDOM", "password": "right"}'),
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
    "a sign-up over an account": ("PROBLEM  Signing up with the name of someone", "POST /signup"),
    "only in memory": ("LOOK AT  What was saved a moment before", "GET /notes/$ID"),
    "a note by its id for anyone": ("LOOK AT  These also work with the --other account", "DELETE /notes/$ID"),
    "any website": ("LOOK AT  The WebSocket takes connections from pages of any website", "https://attacker.example"),
}


async def test_it_finds_each_hole_and_nothing_else(tmp_path: Path) -> None:
    names = ["", *HOLES]
    folders = [tmp_path / str(i) for i in range(len(names))]
    for folder in folders:
        folder.mkdir()
    results = await asyncio.gather(*(attack_server(f, n) for f, n in zip(folders, names, strict=True)))
    code, output = results[0]
    # Writing a note is for every account, which only the author of the server can know.
    assert code == 0 and "0 problems, 1 to look at" in output and "/notes/$ID" not in output, output
    for hole, (code, output) in zip(names[1:], results[1:], strict=True):
        title, case = HOLES[hole]
        assert title in output and case in output, f"{hole}:\n{output}"
        assert code == (1 if title.startswith("PROBLEM") else 0), f"{hole}: exit {code}"
    assert "An answer shows a stack trace" in results[names.index("wrong types")][1]


async def attack_keys(folder: Path, hole: str) -> tuple[int, str]:
    keys = [f"sk_live_{letter * 32}" for letter in "ab"]
    return await attack(
        str(free_port()),
        *("--header", f"Authorization: Bearer {keys[0]}", "--other-header", f"Authorization: Bearer {keys[1]}"),
        *("--request", 'POST /orders {"item": "tea", "amount": 5}', "--request", "GET /orders/$ID"),
        *("--request", 'PUT /told {"url": "https://example.com/hook"}'),
        *("--", "env", f"HOLE={hole}", f"KEY_A={keys[0]}", f"KEY_B={keys[1]}", "node", "keys.mjs"),
        cwd=folder,
    )


# hole in a service with keys → what the report says, and the attack it names
KEY_HOLES = {
    "without a key": ("LOOK AT  These also work without the key", "POST /orders"),
    "an order by its id for anyone": ("LOOK AT  These also work with the key of --other-header", "GET /orders/$ID"),
    "below zero": ("LOOK AT  A number below zero", "POST /orders with amount = -1"),
    "true is one": ("LOOK AT  A number below zero", "POST /orders with amount = true"),
    "no amount is all of it": ("LOOK AT  A number or an address that is left out", "POST /orders without amount"),
    "no address is none any more": ("LOOK AT  A number or an address that is left out", "PUT /told without url"),
    "calls any address": (
        "PROBLEM  The app calls addresses that only it can reach",
        "PUT /told with url = http://127.0.0.1:",
    ),
    "calls it later": (
        "PROBLEM  The app calls addresses that only it can reach",
        "PUT /told with url = http://localhost:",
    ),
    "127.0.0.1 is the only inside": (
        "PROBLEM  The app calls addresses that only it can reach",
        "PUT /told with url = http://[::ffff:127.0.0.1]:",
    ),
    "keys as they are": ("PROBLEM  Keys are kept as they are", "keys.json"),
    "keys in the log": ("PROBLEM  Keys are written to the log", "--header"),
}


async def test_it_finds_each_hole_of_a_service_with_keys(tmp_path: Path) -> None:
    names = ["", *KEY_HOLES]
    folders = [tmp_path / str(i) for i in range(len(names))]
    for folder in folders:
        folder.mkdir()
        shutil.copy(KEYS, folder / "keys.mjs")
    results = await asyncio.gather(*(attack_keys(f, hole) for f, hole in zip(folders, names, strict=True)))
    code, output = results[0]
    # Writing an order and choosing one's own address are for everyone with a key.
    assert code == 0 and "0 problems, 1 to look at" in output and "GET /orders/$ID" not in output, output
    for hole, (code, output) in zip(names[1:], results[1:], strict=True):
        title, case = KEY_HOLES[hole]
        found = [part for part in output.split("\n\n") if title in part]
        assert found and case in found[0], f"{hole}:\n{output}"
        assert code == (1 if title.startswith("PROBLEM") else 0), f"{hole}: exit {code}\n{output}"
        assert "sk_live_" not in output, "the report itself gives no key away"


def site_folder(folder: Path) -> Path:
    folder.mkdir()
    shutil.copy(SITE, folder / "site.mjs")
    (folder / "me.png").write_bytes(PNG)
    return folder


async def attack_site(folder: Path, hole: str) -> tuple[int, str]:
    folder = site_folder(folder)
    other = (
        "login email=bob@example.com" if hole != "a sign-up for administrators" else "signup email=$RANDOM@example.com"
    )
    return await attack(
        str(free_port()),
        *("--login", "POST /login email=ann@example.com&password=the right one"),
        *("--other", f"POST /{other}&password=right as well"),
        *("--once", "POST /names name=$RANDOM", "--request", "POST /names name=$RANDOM"),
        *("--request", "GET /", "--request", "GET /ann", "--request", "GET /notes.csv"),
        *("--request", "POST /notes title=$RANDOM", "--request", "POST /picture picture=@me.png"),
        *("--request", "POST /ann/close"),
        *("--", f"HOLE='{hole}' node site.mjs"),
        cwd=folder,
    )


# hole in a website → what the report says, and the attack it names
SITE_HOLES = {
    "markup in a note": ("PROBLEM  What people write becomes part of the page", "onerror=cf7731()>, then GET /"),
    "a way back to anywhere": (
        "PROBLEM  The app sends its visitors on to any website",
        "/login?next=/\\attacker.example/",
    ),
    "a cookie for scripts": ("PROBLEM  Scripts can read the cookie", "- s"),
    "any website may act": ("PROBLEM  Any website can act for its visitors", "POST /notes from a page on null"),
    "a sister site may act": ("LOOK AT  A sister site", "POST /notes"),
    "signs visitors in from elsewhere": ("LOOK AT  Another website can sign its visitor in", "POST /login"),
    "signs out by address": ("LOOK AT  Opening an address signs people out", "GET /logout"),
    "a session after signing out": ("PROBLEM  Signing out leaves the session open", "POST /logout"),
    "a planted cookie": ("PROBLEM  A cookie that someone planted", "a cookie made up"),
    "looks first, writes later": ("PROBLEM  What may work once worked several times", "POST /names: 20 of 20"),
    "any file is served": (
        "PROBLEM  An uploaded file is served as a page",
        "picture = a web page: GET /picture is text/html",
    ),
    "a formula": ("LOOK AT  A cell of the CSV may be a formula", "GET /notes.csv"),
    "tells who exists": ("LOOK AT  The sign-in tells which accounts exist", "POST /login"),
    "a broken form is a failure": (
        "PROBLEM  Wrong input is answered with 500",
        "POST /names as a form without a boundary",
    ),
    "a page in a frame": ("LOOK AT  Pages can be shown inside another website", "GET /"),
    "everyone may see it": ("LOOK AT  These also work with the --other account", "GET /ann"),
    "everyone may close it": ("LOOK AT  These also work with the --other account", "POST /ann/close"),
    "an origin that begins right": (
        "PROBLEM  Any website can act for its visitors",
        "POST /notes from a page on http://local",
    ),
    "a sign-up for administrators": ("PROBLEM  A field nobody asked for", "POST /signup with role=admin"),
    "a field for administrators": ("PROBLEM  A field nobody asked for", "POST /names with role=admin"),
    "a guess at the type": ("LOOK AT  Uploaded files are served without X-Content-Type", "GET /picture"),
    "a readable password": ("PROBLEM  Passwords are kept as they were typed", "people.json"),
    "a fast hash": ("PROBLEM  Passwords are kept as a fast hash", "sha256"),
}


async def test_it_finds_each_hole_of_a_website(tmp_path: Path) -> None:
    names = ["", *SITE_HOLES]
    few = asyncio.Semaphore(6)

    async def one(number: int, hole: str) -> tuple[int, str]:
        async with few:
            return await attack_site(tmp_path / str(number), hole)

    results = await asyncio.gather(*(one(i, hole) for i, hole in enumerate(names)))
    code, output = results[0]
    # Writing a note is for every account, which only the author of the site can know.
    assert code == 0 and "0 problems, 1 to look at" in output and "/ann" not in output, output
    for hole, (code, output) in zip(names[1:], results[1:], strict=True):
        title, case = SITE_HOLES[hole]
        found = [part for part in output.split("\n\n") if title in part]
        assert found and case in found[0], f"{hole}:\n{output}"
        assert code == (1 if title.startswith("PROBLEM") else 0), f"{hole}: exit {code}\n{output}"


# hole in a chat → what the report says, and the attack it names
TALK_HOLES = {
    "begins like the own address": (
        "LOOK AT  The WebSocket takes connections from websites whose",
        ".attacker.example",
    ),
    "a sandboxed page": ("LOOK AT  The WebSocket takes connections from websites whose", "Origin: null"),
    "a name of your choice": ("PROBLEM  On the WebSocket people can speak in someone else's name", "with from ="),
    "without joining": ("LOOK AT  On the WebSocket a step can be left out", "message 3 without message 2"),
    "without a sign-in": (
        "PROBLEM  On the WebSocket someone who has not signed in",
        "message 3 alone",
    ),
    "as much as you like": ("LOOK AT  One client can send as much as it likes", "1,000 times message 3"),
    "a hundred megabytes": ("LOOK AT  The WebSocket takes very large messages", "refused only after about"),
    "silence": ("LOOK AT  A WebSocket on which nobody signs in stays open", "seconds of silence"),
    "names every object has": ("PROBLEM  The sign-in lets in who has no account", "with name = constructor"),
    "no password is right": (
        "PROBLEM  The sign-in lets in who has no account",
        "with an unknown name and without password",
    ),
    "any true password": ("PROBLEM  The sign-in lets in who has no account", "with password = true"),
}


def chat_folder(folder: Path) -> Path:
    folder.mkdir()
    shutil.copy(TALK, folder / "talk.mjs")
    return folder


async def attack_talk(folder: Path, hole: str) -> tuple[int, str]:
    return await attack(
        str(free_port()),
        *("--login", 'POST /login {"name": "ann", "password": "right"}'),
        *("--ws", "/ws", "--say", '{"token": "$TOKEN"}', "--say", '{"join": true}', "--say", '{"text": "hello"}'),
        *("--", "env", f"HOLE={hole}", "node", "talk.mjs"),
        cwd=folder,
    )


async def test_it_finds_each_hole_of_a_chat(tmp_path: Path) -> None:
    names = ["", *TALK_HOLES]
    results = await asyncio.gather(*(attack_talk(chat_folder(tmp_path / str(i)), hole) for i, hole in enumerate(names)))
    code, output = results[0]
    assert code == 0 and "PROBLEM" not in output and "LOOK AT" not in output, output
    for hole, (code, output) in zip(names[1:], results[1:], strict=True):
        title, case = TALK_HOLES[hole]
        found = [part for part in output.split("\n\n") if title in part]
        assert found and case in found[0], f"{hole}:\n{output}"
        assert output.count("PROBLEM  ") + output.count("LOOK AT  ") == 1, f"{hole}: more than its own\n{output}"
        assert code == (1 if title.startswith("PROBLEM") else 0), f"{hole}: exit {code}\n{output}"


# hole in a store of files → what the report says, and the attack it names
FILE_HOLES = {
    "pages as pages": ("PROBLEM  An uploaded file is served as a page", "GET /files/cf-page.svg is image/svg+xml"),
    "half a file": ("PROBLEM  An upload that breaks off half way", "PUT /files/cf-half-end.txt"),
    "names in a zip": ("PROBLEM  Unpacking a zip writes outside its folder", "a file that leads out of its folder"),
    "links in a zip": ("PROBLEM  Unpacking a zip makes the links in it", "a link to /etc/passwd"),
    "links with any secret": ("PROBLEM  A link opens with a wrong secret", "POST /links: GET /shared/"),
    "links for any file": ("PROBLEM  A link for one thing opens another", "/me.zip"),
    "links for any time": ("PROBLEM  The end of a link can be put off", "POST /links: GET /shared/"),
    "a zip of any size": ("PROBLEM  A small zip fills the disk", "a zip of 200 MB of zeros"),
}


def names_under(folder: Path) -> set[str]:
    return {path.name for path in folder.rglob("*")}


def store_folder(folder: Path) -> Path:
    folder.mkdir()
    with zipfile.ZipFile(folder / "me.zip", "w") as z:
        z.writestr("docs/a.txt", "hello")
    shutil.copy(FILES, folder / "files.py")
    return folder


async def attack_files(folder: Path, hole: str) -> tuple[int, str]:
    return await attack(
        str(free_port()),
        *("--request", "PUT /files/a.txt hello", "--request", "GET /files/a.txt"),
        *("--request", "PUT /files/me.zip @me.zip", "--request", 'POST /unpack {"name": "me.zip"}'),
        *("--request", 'POST /links {"name": "a.txt"}'),
        *("--", "env", f"HOLE={hole}", f"DATA_DIR={folder / 'data'}", sys.executable, "files.py"),
        cwd=folder,
    )


async def test_it_finds_each_hole_of_a_store_of_files(tmp_path: Path) -> None:
    names = ["", *FILE_HOLES]
    results: list[tuple[int, str]] = []
    for i, hole in enumerate(names):  # one after the other: they all look for the same file in /tmp
        results.append(await attack_files(store_folder(tmp_path / str(i)), hole))
    code, output = results[0]
    assert code == 0 and "PROBLEM" not in output and "LOOK AT" not in output, output
    for hole, (code, output) in zip(names[1:], results[1:], strict=True):
        title, case = FILE_HOLES[hole]
        found = [part for part in output.split("\n\n") if title in part]
        assert found and case in found[0], f"{hole}:\n{output}"
        assert code == 1, f"{hole}: exit {code}\n{output}"
        assert "cf-zeros.bin" not in names_under(tmp_path / str(len(names) - 1)), (
            "what filled the disk is removed again"
        )


async def test_it_says_when_its_requests_did_not_get_through(tmp_path: Path) -> None:
    shutil.copy(SITE, tmp_path / "site.mjs")
    port = str(free_port())
    login = ("--login", "POST /login email=ann@example.com&password=the right one")
    code, output = await attack(port, *login, "--request", "POST /note title=a", "--", "node site.mjs", cwd=tmp_path)
    assert code == 0 and "do not work as they were given" in output and "POST /note was answered with 404" in output


@pytest.mark.skipif(sys.platform != "linux", reason="reads memory from /proc and uses addresses of 127.0.0.0/8")
async def test_on_linux_it_also_sees_memory_and_guesses(tmp_path: Path) -> None:
    folders = [tmp_path / name for name in ("size", "guesses", "key", "header")]
    for folder in folders:
        folder.mkdir()
    shutil.copy(SERVER, folders[3] / "server.mjs")
    size, guesses, form, believes, key, header = await asyncio.gather(
        attack_server(folders[0], "any size"),
        attack_server(folders[1], "endless guesses"),
        attack_site(tmp_path / "form", "a form of any size"),
        attack_site(tmp_path / "believes", "believes X-Forwarded-For"),
        attack_server(folders[2], "a right key among wrong ones"),
        attack(
            str(free_port()),
            *("--header", f"Authorization: Bearer {KEY}", "--request", "GET /notes/1"),
            *("--", "env", "HOLE=a right key among wrong ones", f"KEY={KEY}", "node", "server.mjs"),
            cwd=folders[3],
        ),
    )
    for _, output in (size, form):
        assert "keeps whatever it is sent in memory" in output, output
    for _, output in (guesses, believes):
        assert "Passwords can be guessed without end" in output, output
    for code, output in (key, header):
        assert code == 1 and "The right key is refused after wrong ones from the same address" in output, output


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
        ([port, "--request", "POST /a b=@no.png", "--", "true"], "cannot read the file to upload, no.png"),
        ([port, "--other", "POST /login a=b", "--", "true"], "--other needs --login"),
        (
            [port, "--login", 'POST /login {"name": "ann", "password": "no"}', "--", "node server.mjs"],
            "did not sign in",
        ),
    ):
        code, output = await attack(*args, cwd=tmp_path)
        assert code == 2 and words in output, f"{args}: {code} {output}"
