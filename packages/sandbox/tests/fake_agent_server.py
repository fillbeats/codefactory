"""A stand-in agent-server for ProcessSandboxProvider tests: answers /ready, reports its environment, can die early.

Usage: python fake_agent_server.py [--die] --host H --port P
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        body = b"ok"
        if self.path == "/env":
            body = json.dumps({"env": dict(os.environ), "cwd": os.getcwd()}).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        print("request", self.path, flush=True)


def main() -> None:
    args = sys.argv[1:]
    if "--die" in args:
        print("boom: could not start", flush=True)
        sys.exit(3)
    host = args[args.index("--host") + 1]
    port = int(args[args.index("--port") + 1])
    # A child in the same process group, as the agent's shells would be: destroy must end it too.
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
    with open("child.pid", "w") as f:
        f.write(str(child.pid))
    if "--terminal" in args:
        # What an agent's terminal is: a shell in a session of its own, which starts programs and leaves them running.
        # Programs of macOS itself, whose environment nobody can see.
        here = os.getcwd()
        gone = f"cd {here}/workspace/project && nohup /bin/sleep 295 >/dev/null 2>&1 & echo $! > {here}/gone.pid"
        subprocess.Popen(["/bin/sh", "-c", gone], start_new_session=True).wait()  # noqa: S603
        still = f"cd /; nohup /bin/sleep 296 >/dev/null 2>&1 & echo $! > {here}/open.pid; read x"
        subprocess.Popen(["/bin/sh", "-c", still], stdin=subprocess.PIPE, start_new_session=True)  # noqa: S603
    HTTPServer((host, port), Handler).serve_forever()


if __name__ == "__main__":
    main()
