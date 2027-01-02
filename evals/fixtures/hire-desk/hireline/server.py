"""Serve App.handle over HTTP."""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock

from hireline.app import App

MAX_BODY = 64 * 1024


def make_server(app: App, port: int) -> ThreadingHTTPServer:
    lock = Lock()  # the store is not thread safe

    class RequestHandler(BaseHTTPRequestHandler):
        def _respond(self, status: int, payload: object) -> None:
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _dispatch(self) -> None:
            length = int(self.headers.get("content-length") or 0)
            if length > MAX_BODY:
                self._respond(413, {"error": {"code": "too_large", "message": "body too large"}})
                return
            try:
                body = json.loads(self.rfile.read(length)) if length else None
            except ValueError:
                self._respond(400, {"error": {"code": "invalid", "message": "the body is not JSON"}})
                return
            with lock:
                status, payload = app.handle(self.command, self.path, body)
            self._respond(status, payload)

        do_GET = _dispatch
        do_POST = _dispatch

    return ThreadingHTTPServer(("127.0.0.1", port), RequestHandler)
