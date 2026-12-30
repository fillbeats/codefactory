"""The file store that test_attack_tool.py attacks: files by name, zips to unpack, and links that open a file.
One switch (HOLE) per hole."""

import hashlib
import hmac
import json
import mimetypes
import os
import posixpath
import re
import secrets
import stat
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

HOLE = os.environ.get("HOLE", "")
ROOT = Path(os.environ["DATA_DIR"]).resolve()
MAX = 5_000_000
KEY = secrets.token_bytes(32)


def place(name: str) -> Path | None:
    parts = name.split("/")
    fine = name.isprintable() and "\\" not in name and len(name) < 200 and not {"", ".", ".."} & set(parts)
    return ROOT / name if fine and not any(p.startswith(".") for p in parts) else None


def signature(until: str, name: str) -> str:
    covered = {"links for any file": until, "links for any time": name}.get(HOLE, f"{until}/{name}")
    return hmac.new(KEY, covered.encode(), hashlib.sha256).hexdigest()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 10

    def log_message(self, format: str, *args: object) -> None: ...

    def answer(self, status: int, body: bytes = b"{}", kind: str = "application/json", **headers: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def body(self) -> bytes | None:
        length = self.headers.get("Content-Length") or ""
        if not re.fullmatch(r"[0-9]{1,12}", length) or self.headers.get("Transfer-Encoding"):
            self.answer(411)
            return None
        if int(length) > MAX:
            self.answer(413)
            return None
        data = self.rfile.read(int(length))
        if len(data) < int(length) and HOLE != "half a file":
            self.answer(400)
            return None
        return data

    def file(self) -> Path | None:
        try:
            name = unquote(self.path.split("?")[0], errors="strict")
        except UnicodeDecodeError:
            return None
        return place(name.removeprefix("/files/")) if name.startswith("/files/") else None

    def do_GET(self) -> None:
        if self.path == "/":
            return self.answer(200)
        path = self.file()
        shared = re.fullmatch(r"/shared/([0-9]{10})/(\w+)/([\w./-]+)", self.path)
        if shared:
            until, given, name = shared.groups()
            right = HOLE == "links with any secret" or hmac.compare_digest(given, signature(until, name))
            path = place(name) if right and int(until) > time.time() else None
        if path is None or not path.is_file():
            return self.answer(404)
        if HOLE == "pages as pages":
            return self.answer(200, path.read_bytes(), mimetypes.guess_type(path.name)[0] or "text/plain")
        return self.answer(200, path.read_bytes(), "application/octet-stream", Content_Disposition="attachment")

    def do_PUT(self) -> None:
        path, data = self.file(), self.body()
        if data is None:
            return None
        if path is None:
            return self.answer(400)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return self.answer(201)

    def do_POST(self) -> None:
        data = self.body()
        if data is None:
            return None
        try:
            name = json.loads(data)["name"]
            path = place(name)
        except Exception:
            return self.answer(400)
        if path is None or not path.is_file():
            return self.answer(404)
        if self.path == "/links":
            until = str(int(time.time()) + 600)
            return self.answer(201, json.dumps({"url": f"/shared/{until}/{signature(until, name)}/{name}"}).encode())
        try:
            self.unpack(path)
        except Exception:
            return self.answer(400)
        return self.answer(201)

    def unpack(self, path: Path) -> None:
        with zipfile.ZipFile(path) as z:
            members = [m for m in z.infolist() if not m.is_dir()]
            if len(members) > 1000 or (HOLE != "a zip of any size" and sum(m.file_size for m in members) > MAX):
                raise ValueError("too much")
            for m in members:
                link = stat.S_ISLNK(m.external_attr >> 16)
                target = place(m.filename)
                if HOLE == "names in a zip":
                    target = Path(posixpath.normpath(ROOT / m.filename))
                if target is None or (link and HOLE != "links in a zip"):
                    raise ValueError("not taken")
                target.parent.mkdir(parents=True, exist_ok=True)
                if link:
                    target.unlink(missing_ok=True)
                    target.symlink_to(z.read(m).decode())
                    continue
                with z.open(m) as source, target.open("wb") as out:
                    while piece := source.read(1 << 20):
                        out.write(piece)


ROOT.mkdir(parents=True, exist_ok=True)
ThreadingHTTPServer(("127.0.0.1", int(os.environ["PORT"])), Handler).serve_forever()
