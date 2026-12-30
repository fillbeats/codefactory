"""What the two deployment harnesses share: running commands, waiting, probing from inside, and the report."""

from __future__ import annotations

import json
import shlex
import subprocess
import time
import traceback
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from codefactory.api.signing import sign, tool_message

HERE = Path(__file__).parent
ROOT = HERE.parents[1]
RESULTS = HERE / "results"
IMAGES = {
    "api": "codefactory-api:local",
    "worker": "codefactory-worker:local",
    "sandbox": "codefactory-sandbox:local",
}
SECRET = "throwaway-superfill-secret-0123456789"  # noqa: S105 - for the throwaway deployment
TERMINAL = {"succeeded", "failed", "cancelled", "timed_out", "budget_exceeded", "awaiting_approval"}


class Failed(AssertionError):
    pass


def check(condition: object, message: str) -> None:
    if not condition:
        raise Failed(message)


def run(*args: str, stdin: bytes | str | None = None, ok: bool = True, timeout: float = 300) -> str:
    data = stdin.encode() if isinstance(stdin, str) else stdin
    done = subprocess.run(args, input=data, capture_output=True, timeout=timeout, check=False)  # noqa: S603
    text = done.stdout.decode(errors="replace")
    if ok and done.returncode != 0:
        raise Failed(f"{' '.join(args)[:300]}: {done.stderr.decode(errors="replace")[-600:]}{text[-300:]}")
    return text if ok else text + done.stderr.decode(errors="replace")


def wait_for(what: str, test: Callable[[], object], seconds: float = 60, every: float = 1.0) -> Any:
    until = time.monotonic() + seconds
    while True:
        value = test()
        if value:
            return value
        if time.monotonic() > until:
            raise Failed(f"not within {seconds:.0f} s: {what}")
        time.sleep(every)


def load_images(node: str, importer: Sequence[str], images: Sequence[str]) -> None:
    """The images the node does not have yet as they are now, from this computer's Docker."""
    for image in images:
        started = time.monotonic()
        note = f"/var/lib/loaded-{image.replace(':', '-').replace('/', '-')}"
        now = run("docker", "image", "inspect", "-f", "{{.Id}}", image).strip()
        if run("docker", "exec", node, "cat", note, ok=False).strip() == now:
            continue
        with subprocess.Popen(["docker", "save", image], stdout=subprocess.PIPE) as save:  # noqa: S603, S607
            subprocess.run(  # noqa: S603
                ["docker", "exec", "-i", node, *importer],  # noqa: S607
                stdin=save.stdout,
                capture_output=True,
                check=True,
                timeout=900,
            )
        run("docker", "exec", "-i", node, "sh", "-c", f"cat > {note}", stdin=now)
        print(f"  {image} loaded in {time.monotonic() - started:.0f} s", flush=True)


# --------------------------------------------------------------------------------------- small programs run inside

REACH = """
import json, socket, sys
from concurrent.futures import ThreadPoolExecutor
def reach(target):
    host, port = target.rsplit(":", 1)
    try:
        socket.create_connection((host, int(port)), 3).close()
        return True
    except OSError:
        return False
targets = sys.argv[1:]
with ThreadPoolExecutor(20) as pool:
    print(json.dumps(dict(zip(targets, pool.map(reach, targets)))))
"""

GET = """
import http.client, sys
host, port, path, *headers = sys.argv[1:]
c = http.client.HTTPConnection(host, int(port), timeout=15)
c.request("GET", path, headers=dict(h.split("=", 1) for h in headers))
r = c.getresponse()
print(r.status, r.read()[:4000].decode(errors="replace"))
"""

INSIDE = (
    "id -u; ls /var/run/secrets 2>&1; grep -E 'CapEff|CapBnd|NoNewPrivs|Seccomp:' /proc/self/status; "
    "sudo -n id 2>&1; env; cat /proc/1/environ 2>&1 | tr '\\0' '\\n'; ls -la /var/run/docker.sock 2>&1"
)


def check_inside(out: str) -> str:
    """What ``INSIDE`` may print in a sandbox."""
    check(out.startswith("10001"), "not the sandbox user")
    check("CapEff:\t0000000000000000" in out and "CapBnd:\t0000000000000000" in out, f"capabilities: {out[:400]}")
    check("NoNewPrivs:\t1" in out and "Seccomp:\t2" in out, "no_new_privs or seccomp is off")
    check("uid=0" not in out and "kubernetes.io" not in out, "root or a cluster token")
    check("srw" not in out, "the Docker socket is in the sandbox")
    check("throwaway" not in out and SECRET not in out, "a secret of the deployment is in the sandbox")
    return "uid 10001, no capabilities, no token, no secret"


AS_LIVE = """
import asyncio, os, asyncpg

async def main():
    c = await asyncpg.connect(os.environ["CF_LIVE_DATABASE_URL"].replace("+asyncpg", ""))
    print("looked up", len(await c.fetch("SELECT id, live FROM tasks WHERE live_token IS NOT NULL")))
    tables = [f"TABLE {name}" for name in ("task_events", "jobs", "machines", "workspace_secrets")]
    for q in (*tables, "SELECT spec FROM tasks", "SELECT result FROM tasks", "UPDATE tasks SET status = 'pushing'",
              "DELETE FROM tasks", "CREATE TABLE x (a int)"):
        try:
            await c.execute(q)
            print("OPEN", q)
        except asyncpg.InsufficientPrivilegeError:
            print("refused")

asyncio.run(main())
"""


def check_live_account(out: str) -> str:
    """What ``AS_LIVE`` prints when the live gateway's database user can only look up live apps (D-51)."""
    check("looked up" in out and out.count("refused") == 9 and "OPEN" not in out, f"its database user: {out[:400]}")
    return "its database user can only look up live apps"


Ask = Callable[[str, str, str], str]
"""``ask(tool, headers, script)`` runs the script with Python somewhere inside, with ``HOST PORT /tools/<tool>`` put
before the headers."""


def call_tool(ask: Ask, tool: str, given: dict[str, Any] | None = None, *, signed: bool = True) -> str:
    """What the API answers to a tool call of the harness's user, as Superfill sends it."""
    call = f"c{time.time_ns()}"  # the same one twice would be the same task
    request = {"callId": call, "chatId": "chat", "user": {"id": "eval"}, "connectionId": "github", "input": given or {}}
    body = json.dumps(request)
    script = f"BODY = {body!r}\n" + GET.replace(
        'c.request("GET", path,', 'c.request("POST", path, body=sys.stdin.read() or BODY,'
    )
    headers = "content-type=application/json"
    if signed:
        stamp = int(time.time())
        signature = sign(SECRET, stamp, tool_message(tool, body.encode()))
        headers += f" x-superfill-timestamp={stamp} x-superfill-signature={signature}"
    return ask(tool, headers, script)


def signed_and_not(ask: Ask) -> str:
    """The API answers a signed tool call and refuses an unsigned one."""
    unsigned = call_tool(ask, "list_tasks", signed=False)
    signed = call_tool(ask, "list_tasks")
    check(unsigned.startswith("401"), f"unsigned: {unsigned[:200]}")
    check(signed.startswith("200"), f"signed: {signed[:300]}")
    return "unsigned 401, signed 200"


def page_and_pictures(ask: Ask, task: dict[str, Any]) -> str:
    """The plugin page offers the deployment's profiles, and the task's screenshots can be shown (D-83)."""
    page = call_tool(ask, "get_settings")
    offered = [name for name in ("mock", "default", "smart") if f'"value":"{name}"' in page.replace(" ", "")]
    check(offered == ["mock", "default", "smart"], f"profiles offered: {offered}: {page[:600]}")
    pictures = task["result"].get("previews") or []
    check(pictures, "the task has no screenshot")
    shown = call_tool(ask, "get_preview", {"task_id": task["id"], "name": pictures[0]})
    check(shown.startswith("200") and '"mime":"image/' in shown.replace(" ", ""), f"{pictures[0]}: {shown[:300]}")
    return f"{len(offered)} profiles, {pictures[0]} shown"


def compare_reach(got: dict[str, bool], wanted: dict[str, bool], who: str) -> None:
    wrong = [f"{t} {'is' if got[t] else 'is not'} reached" for t in wanted if got[t] is not wanted[t]]
    check(not wrong, f"from {who}: {'; '.join(wrong)}")


# --------------------------------------------------------------------------------------------------- the tasks


class Tasks:
    """Tasks of the deployed worker, made and read by ``in_worker.py`` in its container.

    ``shell(command, stdin)`` runs a shell command in the worker's container."""

    def __init__(self, shell: Callable[[str, str | None, bool], str]) -> None:
        self._shell = shell

    def ask(self, *args: str) -> str:
        self._shell("cat > /tmp/in_worker.py", (HERE / "in_worker.py").read_text(), True)
        up = "python -c \"import socket; socket.create_connection(('127.0.0.1', 8899), 1); print('up')\""
        if "up" not in self._shell(up, None, False):
            self._shell("setsid nohup python /tmp/in_worker.py model > /tmp/model.log 2>&1 &", None, True)
            wait_for("the scripted model", lambda: "up" in self._shell(up, None, False), 30)
        return self._shell(f"python /tmp/in_worker.py {shlex.join(args)}", None, True).strip()

    def new(self, script: str) -> str:
        return self.ask("task", script)

    def show(self, task: str) -> dict[str, Any]:
        return json.loads(self.ask("show", task).splitlines()[-1])

    def working(self, task: str) -> dict[str, Any]:
        def works() -> dict[str, Any] | None:
            state = self.show(task)
            check(state["status"] not in TERMINAL, f"it ended: {state['status']} {state.get('error')}")
            commands = [e for e in state["events"] if e["kind"] == "command"]
            return state if commands else None

        return wait_for(f"the agent works on {task}", works, 90, 2)

    def finished(self, task: str, seconds: float = 180) -> dict[str, Any]:
        return wait_for(f"task {task} ends", lambda: (s := self.show(task))["status"] in TERMINAL and s, seconds, 3)

    def ends_with(self, script: str, code: str, seconds: float = 240) -> str:
        """The task fails for exactly this reason."""
        task = self.finished(self.new(script), seconds)
        check(task["status"] == "failed", f"{task['status']}")
        check(task["error"]["code"] == code, f"it says: {task['error']}")
        return f"{code} after {task['result']['metrics']['duration_s']:.0f} s"


# --------------------------------------------------------------------------------------------------- the report


@dataclass
class Outcome:
    id: str
    title: str
    ok: bool
    note: str
    seconds: float


def attempt(sid: str, title: str, action: Callable[[], str]) -> Outcome:
    started = time.monotonic()
    try:
        ok, note = True, action()
    except Failed as error:
        ok, note = False, str(error)
    except Exception as error:
        traceback.print_exc()
        ok, note = False, f"{type(error).__name__}: {error}"
    out = Outcome(sid, title, ok, note, time.monotonic() - started)
    print(f"{'PASS' if ok else 'FAIL'}  {sid:4} {title}  ({out.seconds:.0f} s) {note[:900]}", flush=True)
    return out


def attempt_all(scenarios: dict[str, Callable[[], str]], only: set[str]) -> list[Outcome]:
    return [
        attempt(sid, " ".join((action.__doc__ or sid).split()), action)
        for sid, action in scenarios.items()
        if sid in only or not only
    ]


def numbered(*actions: Callable[[], str]) -> dict[str, Callable[[], str]]:
    """By the start of their names: ``k4_...`` is K4."""
    return {action.__name__.split("_")[0].upper(): action for action in actions}


def report(name: str, title: str, about: str, outcomes: list[Outcome]) -> Path:
    RESULTS.mkdir(exist_ok=True)
    path = RESULTS / f"{datetime.now(UTC):%Y-%m-%dT%H%M%SZ}-{name}.md"
    ids = {
        key: run("docker", "image", "inspect", "-f", "{{.Id}}", image, ok=False).strip()[7:19]
        for key, image in IMAGES.items()
    }
    commit = run("git", "-C", str(ROOT), "rev-parse", "--short", "HEAD", ok=False).strip()
    lines = [
        f"# {title}, {datetime.now(UTC):%Y-%m-%d %H:%M} UTC",
        "",
        f"{sum(o.ok for o in outcomes)}/{len(outcomes)} passed. {about}; on top of commit {commit}; images {ids}.",
        "",
        "| | Scenario | Result | Time | |",
        "|---|---|---|---|---|",
    ]
    for o in outcomes:
        note = " ".join(o.note.split())[:300].replace("|", "/")
        lines.append(f"| {o.id} | {o.title} | {'pass' if o.ok else '**FAIL**'} | {o.seconds:.0f} s | {note} |")
    path.write_text("\n".join(lines) + "\n")
    return path
