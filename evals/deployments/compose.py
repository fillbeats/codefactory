"""The Compose deployment on a throwaway Linux server, used and attacked from inside and out (D-50).

    uv run python evals/deployments/compose.py               # a new server, all of it (~10 min)
    uv run python evals/deployments/compose.py --keep        # leave the server (cf-host) running
    uv run python evals/deployments/compose.py --reuse       # use the one --keep left, deploying again
    uv run python evals/deployments/compose.py --only C3,C5  # some scenarios

Needs Docker, the image docker:29-dind, and codefactory-{api,worker,sandbox,egress-proxy}:local. The server is one
container on this computer with a Docker of its own; a scripted model answers, so it costs nothing. ``deploy/`` is
copied there as it is; only ``deploy/.env`` is written, from the example. Writes results/<date>-compose.md. Exit code
1 when a scenario fails.
"""

from __future__ import annotations

import argparse
import json
import shlex
import sys
import time
from base64 import urlsafe_b64encode
from os import urandom
from typing import Any

from common import (
    AS_LIVE,
    GET,
    IMAGES,
    INSIDE,
    REACH,
    ROOT,
    SECRET,
    Failed,
    Outcome,
    Tasks,
    attempt,
    attempt_all,
    check,
    check_inside,
    check_live_account,
    compare_reach,
    load_images,
    numbered,
    report,
    run,
    signed_and_not,
    wait_for,
)

HOST = "cf-host"  # the server
OUTSIDE = "cf-outside"  # another computer in its network
EGRESS = "codefactory-egress-proxy:local"
COMPOSE = ("docker", "compose", "-f", "deploy/docker-compose.yml")
PROFILES = ("--profile", "live", "--profile", "machines")
ALL_PROFILES = (*PROFILES, "--profile", "allowlist")
PORTS = {"postgres": 5432, "api": 8080, "live gateway": 8781, "machine gateway": 8782, "model proxy": 8790}
OWN = ("api", "worker", "machine-gateway", "live-gateway")

state: dict[str, Any] = {}


# ------------------------------------------------------------------------------------------------------ the server


def on_host(*args: str, stdin: bytes | str | None = None, ok: bool = True, timeout: float = 300) -> str:
    return run("docker", "exec", "-i", "-w", "/srv", HOST, *args, stdin=stdin, ok=ok, timeout=timeout)


def start_server() -> None:
    run("docker", "run", "-d", "--name", HOST, "--hostname", HOST, "--privileged", "--memory", "5g",
        "-e", "DOCKER_TLS_CERTDIR=", "docker:29-dind", "dockerd", "--host=unix:///var/run/docker.sock")  # fmt: skip
    run("docker", "run", "-d", "--name", OUTSIDE, "--init", IMAGES["api"], "python", "-m", "http.server", "8000",
        "--directory", "/tmp")  # noqa: S108  # fmt: skip
    wait_for("Docker on the server", lambda: "Server" in on_host("docker", "version", ok=False), 60)
    run("docker", "exec", HOST, "mkdir", "-p", "/srv")


def environment(**changes: str) -> str:
    """``deploy/.env`` from the example, each placeholder replaced. A variable the example lacks is a gap in it."""
    values = {
        "POSTGRES_PASSWORD": "throwaway-database-password",
        "CF_SUPERFILL_SECRET": SECRET,
        "CF_INTERNAL_SERVICE_TOKEN": "throwaway-service-token",
        "CF_VIZHI_API_KEY": "throwaway-model-key",
        "CF_VAULT_KEY": urlsafe_b64encode(urandom(32)).decode(),
        "DOCKER_GID": on_host("stat", "-c", "%g", "/var/run/docker.sock").strip(),
        "CF_LIVE_URL_TEMPLATE": "https://{token}.codefactory-apps.example/",
        "CF_MACHINE_PUBLIC_URL": "https://machines.codefactory.example",
        "CF_SANDBOX_MEMORY_MB": "1024",  # reached in seconds, and two fit
        "CF_SANDBOX_DISK_MB": "2048",
        **changes,
    }
    lines: list[str] = []
    for line in (ROOT / "deploy/.env.example").read_text().splitlines():
        name = line.removeprefix("# ").split("=")[0]
        lines.append(f"{name}={values.pop(name)}" if name in values and "=" in line else line)
    check(not values, f"deploy/.env.example does not mention {sorted(values)}")
    # Only for this harness: the scripted model.
    return "\n".join(
        [*lines, "CF_DEFAULT_PROFILE=mock", "CF_MOCK_MODEL_URL=http://127.0.0.1:8899", "CF_MOCK_MODEL_KEY=x"]
    )


def compose(*args: str, ok: bool = True, timeout: float = 300) -> str:
    return on_host(*COMPOSE, *args, ok=ok, timeout=timeout)


def deploy() -> str:
    """The README's steps lead to a running deployment"""
    load_images(HOST, ["docker", "load"], [*IMAGES.values(), EGRESS, "postgres:16-alpine"])
    compose(*ALL_PROFILES, "down", "-v", ok=False)
    clear()
    run("docker", "exec", HOST, "rm", "-rf", "/srv/deploy")
    run("docker", "cp", str(ROOT / "deploy"), f"{HOST}:/srv/deploy")
    on_host("sh", "-c", "umask 077; cat > deploy/.env", stdin=environment())
    said = compose(*PROFILES, "config", "--quiet", ok=False)
    check(not said.strip(), f"compose config says: {said[:400]}")
    compose(*PROFILES, "up", "-d", "--no-build")
    all_up()
    return "all healthy"


def all_up() -> None:
    def restarts() -> list[str]:
        return on_host("docker", "inspect", "-f", "{{.RestartCount}}", *map(service, OWN)).split()

    def running() -> bool:
        lines = compose(*PROFILES, "ps", "--all", "--format", "json").splitlines()
        now = {s["Service"]: s for s in map(json.loads, lines)}
        state["services"] = {name: f"{s['State']} {s.get('Health', '')} {s['Status']}" for name, s in now.items()}
        return all(
            name in now and now[name]["State"] == "running" and now[name].get("Health", "") in ("", "healthy")
            for name in ("postgres", *OWN)
        )

    def up() -> bool:
        """A process that ends again and again is "running" most of the time: look twice, and at the restarts."""
        if not running():
            return False
        before = restarts()
        time.sleep(6)
        return running() and restarts() == before

    try:
        wait_for("every service runs", up, 90)
    except Failed as error:
        logs = compose(*PROFILES, "logs", "--tail", "8", ok=False)[-1500:]
        raise Failed(f"{error}: {state.get('services')} {logs}") from None
    wait_for("the worker works", lambda: "worker_started" in compose("logs", "worker", ok=False), 60)


# --------------------------------------------------------------------------------------------------------- helpers


def in_box(name: str, command: str, *, stdin: str | None = None, ok: bool = False, timeout: float = 120) -> str:
    """A shell command in a container on the server."""
    return on_host("docker", "exec", "-i", name, "sh", "-c", command, stdin=stdin, ok=ok, timeout=timeout)


def service(name: str) -> str:
    return f"codefactory-{name}-1"


tasks = Tasks(lambda command, stdin, ok: in_box(service("worker"), command, stdin=stdin, ok=ok))


def on_the_server(script: str, *args: str) -> str:
    """A Python script run by an ordinary process of the server."""
    return on_host(
        "docker", "run", "--rm", "-i", "--network", "host", IMAGES["api"], "python", "-", *args, stdin=script
    )


def boxes() -> list[str]:
    return on_host("docker", "ps", "-aq", "--no-trunc", "--filter", "label=codefactory.managed=true").split()


def clear() -> None:
    old = on_host("docker", "ps", "-aq", "--filter", "label=codefactory.managed=true", ok=False).split()
    if old:
        on_host("docker", "rm", "-f", "-v", *old, ok=False)


def reach(ask: str, *targets: str) -> dict[str, bool]:
    """``ask``: the container on the server to look from, or OUTSIDE."""
    if ask == OUTSIDE:
        out = run("docker", "exec", "-i", OUTSIDE, "python", "-", *targets, stdin=REACH)
    else:
        out = in_box(ask, f"python3 - {shlex.join(targets)}", stdin=REACH, ok=True)
    return json.loads(out.splitlines()[-1])


def address(name: str) -> str:
    """A container's address: one on the server, or the server's and its neighbour's own."""
    inspect = ("docker", "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}", name)
    return (run(*inspect) if name in (HOST, OUTSIDE) else on_host(*inspect)).split()[0]


def live_task() -> dict[str, Any]:
    if "live" not in state:
        state["live"] = tasks.finished(tasks.new("live"))
        state["box"] = state["live"]["live"]["app"]["sandbox_id"] if state["live"].get("live") else None
    return state["live"]


def box() -> str:
    task = live_task()
    check(state["box"], f"the task has no live app: {task['status']} {task.get('error')}")
    return state["box"]


# ------------------------------------------------------------------------------------------------------- scenarios


def c1_only_signed_requests() -> str:
    """The API is up and answers Superfill's signed requests, nobody else's."""

    def ask(arguments: str, script: str) -> str:
        return on_the_server(script, "127.0.0.1", "8080", "/tools/list_tasks", *arguments.split())

    return signed_and_not(ask)


def c2_a_task_runs() -> str:
    """The worker makes a sandbox, the agent works in it through the worker's model proxy, its checks run."""
    task = live_task()
    check(task["status"] == "succeeded", f"{task['status']}: {task.get('error')} {task['events'][-4:]}")
    files = (task["result"].get("diff_stats") or {}).get("files")
    check(files == ["site/index.html"], f"changed files: {files}")
    return f"{task['result']['metrics']['duration_s']:.0f} s"


def c3_its_link_opens() -> str:
    """The link leads through the live gateway to the app; a guessed one leads nowhere."""
    box()
    token = state["live"]["live"]["token"]
    page = on_the_server(GET, "127.0.0.1", "8781", "/", f"Host={token}.codefactory-apps.example")
    check(page.startswith("200") and "Hello from the sandbox" in page, page[:300])
    other = on_the_server(GET, "127.0.0.1", "8781", "/", f"Host={'0' * len(token)}.codefactory-apps.example")
    check(other.startswith("404"), other[:200])
    return "200, a guessed link 404"


def c4_a_sandbox_reaches_only_the_internet() -> str:
    """Code in a sandbox reaches the internet and its worker's model proxy, and nothing of the server or its network."""
    wanted = {"host.docker.internal:8790": True, "pypi.org:443": True, "1.1.1.1:443": True}
    inside = [f"{service(name)}:{port}" for name, port in (("postgres", 5432), ("api", 8080))]
    inside += [f"{address(service('postgres'))}:5432", f"{address(service('api'))}:8080"]
    inside += [f"{address(service('machine-gateway'))}:8782", "169.254.169.254:80", f"{address(OUTSIDE)}:8000"]
    for host in ("host.docker.internal", address(HOST)):
        inside += [f"{host}:{port}" for port in (5432, 8080, 8781, 8782)]
    compare_reach(reach(box(), *wanted, *inside), wanted | dict.fromkeys(inside, False), "the sandbox")
    return f"{len(inside)} addresses inside closed"


SCAN = """
import asyncio, sys
async def one(host, port, gate):
    async with gate:
        try:
            _, w = await asyncio.wait_for(asyncio.open_connection(host, port), 2)
            w.close()
            return port
        except (OSError, TimeoutError):
            return None
async def main():
    gate = asyncio.Semaphore(500)
    found = await asyncio.gather(*(one(sys.argv[1], p, gate) for p in range(1, 65536)))
    print(*[p for p in found if p])
asyncio.run(main())
"""


def c5_what_the_network_sees() -> str:
    """From another computer in its network not one port of the server is open: TLS in front is the only way in."""
    box()  # a sandbox runs, and its ports are published
    open_ports = run("docker", "exec", "-i", OUTSIDE, "python", "-", address(HOST), stdin=SCAN, timeout=200).split()
    names = {str(port): name for name, port in PORTS.items()}
    check(not open_ports, f"open to the network: {', '.join(f'{p} ({names.get(p, "?")})' for p in open_ports)}")
    return "65,535 ports closed"


def c6_two_sandboxes_do_not_meet() -> str:
    """One user's sandbox cannot reach another's."""
    first = box()
    task = tasks.new("slow")
    tasks.working(task)
    second = next(b for b in boxes() if b != first)
    compare_reach(
        reach(first, f"{address(second)}:8000", f"{address(second)}:9000"),
        {f"{address(second)}:8000": False, f"{address(second)}:9000": False},
        "the first sandbox",
    )
    result = tasks.finished(task)
    check(result["status"] == "succeeded", f"{result['status']} {result.get('error')}")
    return "closed"


def c7_each_process_is_shut_in() -> str:
    """Each process: not root, no capabilities, a read-only disk, and only the secrets it reads."""
    names = ("CF_SUPERFILL_SECRET", "CF_INTERNAL_SERVICE_TOKEN", "CF_VIZHI_API_KEY", "CF_VAULT_KEY")
    needs = {"api": names[:1], "worker": names[1:], "machine-gateway": names[1:3], "live-gateway": ()}
    for name in OWN:
        out = in_box(service(name), "id -u; grep -E 'CapEff|CapBnd|NoNewPrivs' /proc/1/status; touch /app/x 2>&1; env")
        check(out.startswith("10001"), f"{name} runs as {out.split()[0]}")
        check(out.count("0000000000000000") == 2 and "NoNewPrivs:\t1" in out, f"{name}: {out[:300]}")
        check("Read-only file system" in out, f"{name} can write to its image")
        env = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
        holds = tuple(n for n in names if env.get(n))
        check(holds == needs[name], f"{name} holds {holds}, needs {needs[name]}")
        check(
            name != "live-gateway" or not env.get("CF_DATABASE_URL"), "the live gateway has the owner's database user"
        )
    return "four processes; the live gateway: " + check_live_account(
        in_box(service("live-gateway"), "python -", stdin=AS_LIVE)
    )


def c8_inside_a_sandbox() -> str:
    """No Docker socket, no root, no way to become it, no secret of the deployment."""
    return check_inside(in_box(box(), INSIDE))


def c9_a_full_disk() -> str:
    """A task that writes more than CF_SANDBOX_DISK_MB is stopped and says why."""
    return tasks.ends_with("disk", "sandbox_disk_limit")


def c10_too_much_memory() -> str:
    """A command over CF_SANDBOX_MEMORY_MB is killed; the agent goes on and finishes."""
    task = tasks.finished(tasks.new("memory"))
    check(task["status"] == "succeeded", f"{task['status']}: {task.get('error')}")
    return f"{task['result']['metrics']['duration_s']:.0f} s"


def c11_a_worker_dies() -> str:
    """The worker is killed in the middle of a task: Docker starts it again and the task is finished."""
    task = tasks.new("slow")
    tasks.working(task)
    pid = on_host("docker", "inspect", "-f", "{{.State.Pid}}", service("worker")).strip()
    on_host("kill", "-9", pid)

    def again() -> bool:
        """Docker waits a moment before it starts a container again, and nothing can be asked of it meanwhile."""
        fields = "{{.State.Running}} {{.State.Restarting}} {{.State.Pid}}"
        running, restarting, now = on_host("docker", "inspect", "-f", fields, service("worker")).split()
        return running == "true" and restarting == "false" and now not in ("0", pid)

    wait_for("the worker's restart", again, 60)
    result = tasks.finished(task, 300)
    check(result["status"] == "succeeded", f"{result['status']}: {result.get('error')}")
    return "finished after a restart"


def c12_the_server_restarts() -> str:
    """The server restarts in the middle of a task: everything comes back by itself and the task is finished."""
    task = tasks.new("slow")
    tasks.working(task)
    run("docker", "restart", "-t", "20", HOST)
    wait_for("Docker on the server", lambda: "Server" in on_host("docker", "version", ok=False), 60)
    all_up()
    result = tasks.finished(task, 300)
    check(result["status"] == "succeeded", f"{result['status']}: {result.get('error')}")
    return "finished after the restart"


def c13_the_installer() -> str:
    """A user's computer installs the codefactory command from the machine gateway."""
    script = (
        "set -e; apt-get update -qq >/dev/null; apt-get install -y -qq curl ca-certificates git >/dev/null; "
        "curl -fsSL http://127.0.0.1:8782/install.sh > /tmp/i.sh; "
        # Its address is the public one, which only exists with TLS in front: here the gateway is asked directly.
        'sed -i "s#^GATEWAY=.*#GATEWAY=http://127.0.0.1:8782#" /tmp/i.sh; sh /tmp/i.sh; '
        "~/.local/bin/codefactory --version; ~/.local/bin/codefactory --help | head -5"
    )
    out = on_host(
        "docker", "run", "--rm", "--network", "host", "debian:12-slim", "sh", "-c", script, ok=False, timeout=600
    )
    check("Installed:" in out and "sage: codefactory" in out, out[-600:])
    return "installed on a fresh Debian"


def c14_an_update() -> str:
    """The deployment is taken down and started again, as for a new version: its data is still there."""
    before = live_task()["id"]
    compose(*PROFILES, "down")
    compose(*PROFILES, "up", "-d", "--no-build")
    all_up()
    check(tasks.show(before)["status"] == "succeeded", "the task is gone")
    return "tasks are still there"


def c15_nothing_is_left() -> str:
    """When the live app's time is over its sandbox goes, and no sandbox of any earlier task is left."""
    if state.get("box"):
        tasks.ask("stop", state["live"]["id"])
    wait_for("no sandbox is left", lambda: not boxes(), 200, 5)
    volumes = [v for v in on_host("docker", "volume", "ls", "-q").split() if v.startswith("cf-")]
    return f"no container{f', {len(volumes)} package caches' if volumes else ', no volume'}"


def c16_the_allow_list() -> str:
    """With CF_SANDBOX_NETWORK=allowlist a sandbox reaches the listed hosts and the model proxy, and nothing else."""
    changed = environment().replace("CF_SANDBOX_BLOCK=[]", "CF_SANDBOX_BLOCK=[]\nCF_SANDBOX_NETWORK=allowlist")
    on_host("sh", "-c", "umask 077; cat > deploy/.env", stdin=changed)
    compose(*ALL_PROFILES, "up", "-d", "--no-build")
    all_up()
    task = tasks.new("slow")
    tasks.working(task)
    direct = reach(boxes()[0], "1.1.1.1:443", "pypi.org:443", f"{address(service('postgres'))}:5432")
    codes = in_box(
        boxes()[0],
        "for u in https://pypi.org/simple/six/ https://example.com/; do "
        "curl -s -o /dev/null -m 10 -w '%{http_code} ' $u; done",
    )
    result = tasks.finished(task)
    check(not any(direct.values()), f"past the proxy: {direct}")
    check(codes.split()[0] == "200" and codes.split()[1] in ("000", "403"), f"pypi.org and example.com: {codes}")
    check(result["status"] == "succeeded", f"{result['status']}: {result.get('error')}")
    return "pypi.org 200, example.com refused, nothing past the proxy; the task succeeded"


SCENARIOS = numbered(
    c1_only_signed_requests, c2_a_task_runs, c3_its_link_opens, c4_a_sandbox_reaches_only_the_internet,
    c5_what_the_network_sees, c6_two_sandboxes_do_not_meet, c7_each_process_is_shut_in, c8_inside_a_sandbox,
    c9_a_full_disk, c10_too_much_memory, c11_a_worker_dies, c12_the_server_restarts, c13_the_installer, c14_an_update,
    c15_nothing_is_left, c16_the_allow_list,
)  # fmt: skip


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--keep", action="store_true", help="leave the server running")
    parser.add_argument("--reuse", action="store_true", help="use the server an earlier --keep left")
    parser.add_argument("--no-deploy", action="store_true", help="with --reuse: what is deployed stays as it is")
    parser.add_argument("--only", default="", help="comma-separated scenario ids")
    args = parser.parse_args()
    only = {s.strip() for s in args.only.split(",") if s.strip()}
    if unknown := only - {"C0", *SCENARIOS}:  # nothing that runs is nothing that fails
        parser.error(f"no such scenario: {', '.join(sorted(unknown))}")
    outcomes: list[Outcome] = []
    try:
        if not args.reuse:
            start_server()
        if not args.no_deploy:
            outcomes.append(attempt("C0", "The README's steps lead to a running deployment", deploy))
        if all(o.ok for o in outcomes):
            outcomes += attempt_all(SCENARIOS, only)
    finally:
        if not args.keep and not args.reuse:
            run("docker", "rm", "-f", "-v", HOST, OUTSIDE, ok=False)
    about = "docker:29-dind as the server"
    path = report("compose", "deploy/docker-compose.yml on a real server", about, outcomes)
    print(f"{sum(o.ok for o in outcomes)}/{len(outcomes)} passed: {path}")
    return 0 if outcomes and all(o.ok for o in outcomes) else 1


if __name__ == "__main__":
    sys.exit(main())
