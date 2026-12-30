"""Superfill and GitHub, as far as a task needs them (laptops.py runs this in a container of its own).

It hands out repository tokens as Superfill's broker does, is a Git server for ``acme/site``, and takes pull requests.
A token for reading cannot push, as with GitHub. ``GET /seen`` says what was asked for.
"""

from __future__ import annotations

import json
import subprocess
from base64 import b64decode
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

SERVICE_TOKEN = "throwaway-service-token"  # noqa: S105 - of the harness
ROOT = Path("/tmp/git")  # noqa: S108 - in a throwaway container
REPOSITORY = "acme/site"
seen: dict[str, list[object]] = {"tokens": [], "pushes": [], "pull_requests": []}


def git(*args: str, cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)  # noqa: S603, S607


def make_repository() -> None:
    work, bare = ROOT / "work", ROOT / f"{REPOSITORY}.git"
    work.mkdir(parents=True)
    git("init", "-q", "-b", "main", cwd=work)
    (work / "README.md").write_text("# A small site\n")
    git("add", "-A", cwd=work)
    git("-c", "user.name=Ann", "-c", "user.email=ann@acme.example", "commit", "-qm", "First", cwd=work)
    bare.parent.mkdir(parents=True)
    git("clone", "-q", "--bare", str(work), str(bare), cwd=ROOT)
    git("config", "http.receivepack", "true", cwd=bare)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        pass

    def answer(self, status: int, data: object) -> None:
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def body(self) -> bytes:
        return self.rfile.read(int(self.headers.get("content-length") or 0))

    def allowed(self) -> str | None:
        """What the token that was sent may do: ``pull`` or ``push``."""
        kind, _, value = (self.headers.get("authorization") or "").partition(" ")
        if kind.lower() == "basic":
            value = b64decode(value).decode().partition(":")[2]
        return value.removeprefix("ghs_harness_") if value.startswith("ghs_harness_") else None

    def do_GET(self) -> None:
        self.serve(b"")

    def do_POST(self) -> None:
        self.serve(self.body())

    def serve(self, body: bytes) -> None:
        url = urlsplit(self.path)
        if url.path == "/seen":
            return self.answer(200, seen)
        if url.path == "/api/internal/github/token":
            if self.headers.get("authorization") != f"Bearer {SERVICE_TOKEN}":
                return self.answer(401, {"error": "unauthorized"})
            asked = json.loads(body)
            seen["tokens"].append([asked["repository"], asked["access"]])
            expires = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
            return self.answer(
                200, {"token": f"ghs_harness_{asked['access']}", "expiresAt": expires, "installationId": 1}
            )
        if self.allowed() is None:
            self.send_response(401)
            self.send_header("www-authenticate", "Basic")
            self.send_header("content-length", "0")
            return self.end_headers()
        if url.path == f"/repos/{REPOSITORY}":
            return self.answer(200, {"default_branch": "main"})
        if url.path == f"/repos/{REPOSITORY}/pulls":
            if self.command == "GET":
                return self.answer(200, [])
            seen["pull_requests"].append(json.loads(body))
            return self.answer(201, {"number": 1, "html_url": f"https://github.example.com/{REPOSITORY}/pull/1"})
        if url.path.startswith(f"/{REPOSITORY}.git/"):
            return self.git(url.path, url.query, body)
        self.answer(404, {"message": "Not Found"})

    def git(self, path: str, query: str, body: bytes) -> None:
        if "git-receive-pack" in path + query:
            if self.allowed() != "push":
                return self.answer(403, {"message": "This token only reads."})
            if self.command == "POST":
                seen["pushes"].append(len(body))
        environment = {
            "PATH": "/usr/bin:/bin",
            "GIT_PROJECT_ROOT": str(ROOT),
            "GIT_HTTP_EXPORT_ALL": "1",
            "PATH_INFO": path,
            "QUERY_STRING": query,
            "REQUEST_METHOD": self.command,
            "CONTENT_TYPE": self.headers.get("content-type") or "",
            "CONTENT_LENGTH": str(len(body)),
            "HTTP_CONTENT_ENCODING": self.headers.get("content-encoding") or "",
            "GIT_PROTOCOL": self.headers.get("git-protocol") or "",
            "REMOTE_USER": "harness",
        }
        done = subprocess.run(
            ["git", "http-backend"],  # noqa: S607
            input=body,
            env=environment,
            capture_output=True,
            check=False,
        )
        head, _, answer = done.stdout.partition(b"\r\n\r\n")
        headers = dict(line.split(": ", 1) for line in head.decode().split("\r\n") if ": " in line)
        self.send_response(int(headers.pop("Status", "200").split()[0]))
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("content-length", str(len(answer)))
        self.end_headers()
        self.wfile.write(answer)


make_repository()
ThreadingHTTPServer(("0.0.0.0", 80), Handler).serve_forever()  # noqa: S104 - inside its container
