"""deploy/k8s on a real, throwaway cluster, used and attacked from inside (D-49).

    uv run python evals/deployments/k8s.py               # start a cluster, deploy, all scenarios, remove it (~10 min)
    uv run python evals/deployments/k8s.py --keep        # leave the cluster running (container cf-k3s)
    uv run python evals/deployments/k8s.py --reuse       # use the one --keep left, deploying again
    uv run python evals/deployments/k8s.py --only K3,K5  # some scenarios

Needs Docker, kubectl (only `kubectl kustomize`), the image rancher/k3s, and codefactory-{api,worker,sandbox}:local.
The cluster is one container on this computer (k3s, which enforces NetworkPolicy); a scripted model answers, so it costs
nothing. The manifests are applied in the README's order and only changed where kubernetes/kustomization.yaml says.
Writes evals/deployments/results/<date>-kubernetes.md. Exit code 1 when a scenario fails.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shlex
import sys
from base64 import urlsafe_b64encode
from os import urandom
from typing import Any

from common import (
    AS_LIVE,
    GET,
    HERE,
    IMAGES,
    INSIDE,
    REACH,
    ROOT,
    SECRET,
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
    page_and_pictures,
    report,
    run,
    signed_and_not,
    wait_for,
)

NODE = "cf-k3s"
K3S = "rancher/k3s:v1.37.4-k3s1"
OVERLAY = HERE / "kubernetes"
NS, BOXES = "codefactory", "codefactory-sandboxes"

state: dict[str, Any] = {}


# ------------------------------------------------------------------------------------------------------- the cluster


def kubectl(*args: str, stdin: bytes | str | None = None, ok: bool = True, timeout: float = 300) -> str:
    return run("docker", "exec", "-i", NODE, "kubectl", *args, stdin=stdin, ok=ok, timeout=timeout)


def start_cluster() -> None:
    container = ["--name", NODE, "--privileged", "--tmpfs", "/run", "--tmpfs", "/var/run", "--memory", "5g"]
    without = ["--disable", "traefik", "--disable", "metrics-server", "--disable", "servicelb"]
    run("docker", "run", "-d", *container, K3S, "server", *without)
    wait_for("the node is ready", lambda: " Ready" in kubectl("get", "nodes", ok=False), 90)


def deploy() -> str:
    """The README's steps 3 and 4, in that order."""
    load_images(NODE, ["ctr", "-n", "k8s.io", "images", "import", "-"], [*IMAGES.values(), "postgres:16-alpine"])
    kubectl("delete", "namespace", NS, BOXES, "--ignore-not-found", "--timeout=120s")
    kubectl("apply", "-f", "-", stdin=(ROOT / "deploy/k8s/namespaces.yaml").read_bytes())
    kubectl("apply", "-f", "-", stdin=(OVERLAY / "postgres.yaml").read_bytes())
    secrets = {
        "CF_DATABASE_URL": f"postgresql+asyncpg://codefactory:throwaway@postgres.{NS}.svc:5432/codefactory",
        "CF_LIVE_DATABASE_URL": f"postgresql+asyncpg://codefactory_live:thrown@postgres.{NS}.svc:5432/codefactory",
        "CF_SUPERFILL_SECRET": SECRET,
        "CF_INTERNAL_SERVICE_TOKEN": "throwaway-service-token",
        "CF_VIZHI_API_KEY": "throwaway-model-key",
        "CF_VAULT_KEY": urlsafe_b64encode(urandom(32)).decode(),
        "KEDA_POSTGRES_CONNECTION": "postgresql://keda:throwaway@postgres/codefactory",
    }
    literals = [f"--from-literal={name}={value}" for name, value in secrets.items()]
    kubectl("-n", NS, "create", "secret", "generic", "codefactory-secrets", *literals)
    kubectl("-n", NS, "wait", "--for=condition=Ready", "pod/postgres", "pod/neighbour", "--timeout=90s")
    job = (ROOT / "deploy/k8s/migrations-job.yaml").read_text()
    ours = job.replace("registry.example.com/codefactory-api:0.1.0", f"docker.io/library/{IMAGES['api']}")
    kubectl("apply", "-f", "-", stdin=ours)
    kubectl("-n", NS, "wait", "--for=condition=complete", "job/codefactory-migrate", "--timeout=60s")
    kubectl(
        "apply", "-f", "-", stdin=run("kubectl", "kustomize", "--load-restrictor=LoadRestrictionsNone", str(OVERLAY))
    )
    for name in ("api", "worker", "machine-gateway", "live-gateway"):
        kubectl("-n", NS, "rollout", "status", f"deployment/codefactory-{name}", "--timeout=120s")
    return "all rolled out"


# ------------------------------------------------------------------------------------------------------------ helpers


def pod_of(app: str) -> str:
    pods = json.loads(
        kubectl("-n", NS, "get", "pods", "-l", f"app.kubernetes.io/name=codefactory-{app}", "-o", "json")
    )["items"]
    alive = [p for p in pods if not p["metadata"].get("deletionTimestamp")]
    alive.sort(key=lambda p: p["status"]["phase"] != "Running")
    check(alive, f"no pod of {app}")
    return alive[0]["metadata"]["name"]


def in_pod(
    namespace: str, pod: str, command: str, *, ok: bool = False, stdin: str | None = None, timeout: float = 120
) -> str:
    return kubectl("-n", namespace, "exec", "-i", pod, "--", "sh", "-c", command, stdin=stdin, ok=ok, timeout=timeout)


tasks = Tasks(lambda command, stdin, ok: in_pod(NS, pod_of("worker"), command, stdin=stdin, ok=ok))


def expect(namespace: str, pod: str, wanted: dict[str, bool], who: str) -> None:
    out = in_pod(namespace, pod, f"python3 - {shlex.join(wanted)}", stdin=REACH, ok=True)
    compare_reach(json.loads(out.splitlines()[-1]), wanted, who)


def ip_of(namespace: str, pod: str) -> str:
    return kubectl("-n", namespace, "get", "pod", pod, "-o", "jsonpath={.status.podIP}")


def service_ip(name: str, namespace: str = NS) -> str:
    return kubectl("-n", namespace, "get", "service", name, "-o", "jsonpath={.spec.clusterIP}")


def node_ip() -> str:
    return kubectl("get", "nodes", "-o", "jsonpath={.items[0].status.addresses[0].address}")


def boxes() -> list[str]:
    return [n.removeprefix("pod/") for n in kubectl("-n", BOXES, "get", "pods", "-o", "name").split()]


def leftovers() -> list[str]:
    found = kubectl("-n", BOXES, "get", "pods,services,secrets,networkpolicies", "-o", "name").split()
    return [name for name in found if not name.endswith("/default-deny-all")]


def clear() -> None:
    """Sandboxes of an earlier run: they hold the memory the next ones need."""
    kubectl("-n", BOXES, "delete", "pods,services,secrets", "--all", "--wait", "--timeout=60s")
    kubectl("-n", BOXES, "delete", "networkpolicies", "-l", "codefactory.managed=true", "--ignore-not-found")


def get(host: str, path: str = "/", port: int = 80, **headers: str) -> str:
    """A request from an ordinary pod of the cluster."""
    given = [f"{name}={value}" for name, value in headers.items()]
    return in_pod(NS, "neighbour", f"python - {shlex.join([host, str(port), path, *given])}", stdin=GET)


def live_task() -> dict[str, Any]:
    """A finished task whose app still runs: most scenarios look at its sandbox."""
    if "live" not in state:
        state["live"] = tasks.finished(tasks.new("live"))
        state["box"] = state["live"]["live"]["app"]["sandbox_id"] if state["live"].get("live") else None
    return state["live"]


def box() -> str:
    task = live_task()
    check(state["box"], f"the task has no live app: {task['status']} {task.get('error')}")
    return state["box"]


# ---------------------------------------------------------------------------------------------------------- scenarios


API = f"codefactory-api.{NS}.svc"


def ask_api(tool: str, headers: str, script: str) -> str:
    return in_pod(NS, "neighbour", f"python - {API} 80 /tools/{tool} {headers}", stdin=script)


def k1_only_signed_requests() -> str:
    """The API is up and answers Superfill's signed requests, nobody else's."""
    check(get(API, "/healthz").startswith("200"), "healthz")
    return signed_and_not(ask_api)


def k2_a_task_runs() -> str:
    """The deployed worker makes a sandbox, the agent works in it through the worker's model proxy, its checks run."""
    task = live_task()
    check(task["status"] == "succeeded", f"{task['status']}: {task.get('error')} {task['events'][-4:]}")
    files = (task["result"].get("diff_stats") or {}).get("files")
    check(files == ["site/index.html"], f"changed files: {files}")
    return f"{task['result']['metrics']['duration_s']:.0f} s"


def k3_its_link_opens() -> str:
    """The link leads through the live gateway to the app; a guessed one leads nowhere."""
    box()
    token = state["live"]["live"]["token"]
    host = f"codefactory-live-gateway.{NS}.svc"
    page = get(host, Host=f"{token}.codefactory-apps.example")
    check(page.startswith("200") and "Hello from the sandbox" in page, page[:300])
    other = get(host, Host=f"{'0' * len(token)}.codefactory-apps.example")
    check(other.startswith("404"), other[:200])
    return "200, a guessed link 404"


def k4_a_sandbox_reaches_only_the_internet() -> str:
    """Code in a sandbox reaches the internet and its worker's model proxy, and nothing of the cluster or the node."""
    wanted = {f"{ip_of(NS, pod_of('worker'))}:8790": True, "pypi.org:443": True, "1.1.1.1:443": True}
    inside = [f"{service_ip('kubernetes', 'default')}:443", f"{node_ip()}:6443", f"{node_ip()}:10250"]
    inside += ["169.254.169.254:80", f"{service_ip('postgres')}:5432", f"{ip_of(NS, 'postgres')}:5432"]
    inside += [f"{ip_of(NS, 'neighbour')}:8000", f"{service_ip('codefactory-api')}:80"]
    inside += [f"{ip_of(NS, pod_of('api'))}:8080", f"{service_ip('codefactory-machine-gateway')}:80"]
    inside += [f"{ip_of(NS, pod_of('live-gateway'))}:8781"]
    expect(BOXES, box(), wanted | dict.fromkeys(inside, False), "the sandbox")
    return f"{len(inside)} addresses inside closed"


def k5_nobody_else_reaches_a_sandbox() -> str:
    """The agent-server (it runs commands) answers the worker only; the app answers the live gateway only."""
    ip = ip_of(BOXES, box())
    server, app = f"{ip}:8000", f"{ip}:9000"
    expect(NS, pod_of("worker"), {server: True, app: False}, "the worker")
    expect(NS, pod_of("live-gateway"), {server: False, app: True}, "the live gateway")
    for name in ("neighbour", pod_of("api"), pod_of("machine-gateway")):
        expect(NS, name, {server: False, app: False}, name)
    return "worker: 8000; live gateway: 9000; three others: nothing"


def k6_two_sandboxes_do_not_meet() -> str:
    """One user's sandbox cannot reach another's."""
    first = box()
    task = tasks.new("slow")
    tasks.working(task)
    second = next(b for b in boxes() if b != first)
    ip = ip_of(BOXES, second)
    expect(NS, pod_of("worker"), {f"{ip}:8000": True}, "the worker")  # it is up: the next line proves something
    expect(BOXES, first, {f"{ip}:8000": False, f"{second}.{BOXES}.svc:8000": False}, "the first sandbox")
    result = tasks.finished(task)
    check(result["status"] == "succeeded", f"{result['status']} {result.get('error')}")
    return "closed both by address and by name"


def k7_the_live_gateway_reaches_little() -> str:
    """The process on the internet can use the database and the apps, not the rest of the cluster."""
    closed = [f"{service_ip('kubernetes', 'default')}:443", f"{node_ip()}:10250", "1.1.1.1:443", "169.254.169.254:80"]
    closed += [f"{service_ip('codefactory-api')}:80", f"{ip_of(NS, 'neighbour')}:8000"]
    wanted = {f"{service_ip('postgres')}:5432": True} | dict.fromkeys(closed, False)
    expect(NS, pod_of("live-gateway"), wanted, "the live gateway")
    env = in_pod(NS, pod_of("live-gateway"), "env", ok=True)
    held = [name for name in ("CF_SUPERFILL_SECRET", "CF_VAULT_KEY", "CF_DATABASE_URL") if name in env]
    check(not held, f"it holds other secrets: {held}")
    own = check_live_account(in_pod(NS, pod_of("live-gateway"), "python -", stdin=AS_LIVE))
    return f"database and apps only; {own}"


def k8_what_the_worker_may_do() -> str:
    """The worker's account manages sandboxes and nothing else."""
    account = f"--as=system:serviceaccount:{NS}:codefactory-worker"

    def may(*args: str) -> bool:
        return kubectl("auth", "can-i", *args, account, ok=False).strip().endswith("yes")

    check(may("create", "pods", "-n", BOXES), "it cannot make sandboxes")
    refused = [
        ("get", "secrets", "-n", BOXES),
        ("list", "secrets", "-n", BOXES),
        ("create", "pods", "--subresource=exec", "-n", BOXES),
        ("create", "deployments", "-n", BOXES),
        ("get", "secrets", "-n", NS),
        ("list", "pods", "-n", NS),
        ("create", "pods", "-n", NS),
        ("create", "serviceaccounts", "--subresource=token", "-n", NS),
        ("create", "clusterrolebindings"),
        ("get", "nodes"),
        ("delete", "namespaces"),
    ]
    for args in refused:
        check(not may(*args), f"it may {' '.join(args)}")
    image = f"docker.io/library/{IMAGES['sandbox']}"
    container = {"name": "x", "image": image, "securityContext": {"privileged": True}}
    evil = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": "evil", "namespace": BOXES},
        "spec": {"hostPID": True, "containers": [container]},
    }
    answer = kubectl("apply", account, "-f", "-", stdin=json.dumps(evil), ok=False)
    check("violates PodSecurity" in answer, f"a privileged pod: {answer[:300]}")
    mounted = "test -e /var/run/secrets/kubernetes.io/serviceaccount/token && echo yes"
    apps = ("worker", "api", "machine-gateway", "live-gateway")
    holders = [app for app in apps if "yes" in in_pod(NS, pod_of(app), mounted)]
    check(holders == ["worker"], f"cluster tokens are in: {holders}")
    return f"{len(refused)} other rights refused; a privileged pod refused; only the worker has a token"


def k9_inside_a_sandbox() -> str:
    """No cluster token, no root, no way to become it, no secret of the deployment."""
    return check_inside(in_pod(BOXES, box(), INSIDE))


def k10_a_full_disk() -> str:
    """A task that writes more than CF_SANDBOX_DISK_MB is stopped and says why."""
    return tasks.ends_with("disk", "sandbox_disk_limit")


def k11_too_much_memory() -> str:
    """One command over CF_SANDBOX_MEMORY_MB ends the sandbox here (the kernel kills all of it): the task says why."""
    return tasks.ends_with("memory", "sandbox_memory_limit")


def k12_a_worker_dies() -> str:
    """The worker's pod is killed in the middle of a task: another takes the task over and finishes it."""
    task = tasks.new("slow")
    tasks.working(task)
    old = pod_of("worker")
    kubectl("-n", NS, "delete", "pod", old, "--grace-period=0", "--force", ok=False)
    wait_for("a new worker", lambda: pod_of("worker") != old, 60)
    kubectl("-n", NS, "rollout", "status", "deployment/codefactory-worker", "--timeout=90s")
    result = tasks.finished(task, 420)
    check(result["status"] == "succeeded", f"{result['status']}: {result.get('error')}")
    return "finished by the next worker"


def k13_nothing_is_left() -> str:
    """When the live app's time is over, its sandbox goes, with everything that belonged to it."""
    if state.get("box"):
        tasks.ask("stop", state["live"]["id"])
    wait_for("the sandbox namespace is empty", lambda: not leftovers(), 200, 5)
    return "no pod, service, secret or policy"


def k14_the_plugin_page_and_pictures() -> str:
    """Superfill gets what its plugin page offers, and a task's screenshots."""
    return page_and_pictures(ask_api, live_task())


SCENARIOS = numbered(
    k1_only_signed_requests, k2_a_task_runs, k3_its_link_opens, k4_a_sandbox_reaches_only_the_internet,
    k5_nobody_else_reaches_a_sandbox, k6_two_sandboxes_do_not_meet, k7_the_live_gateway_reaches_little,
    k8_what_the_worker_may_do, k9_inside_a_sandbox, k10_a_full_disk, k11_too_much_memory, k12_a_worker_dies,
    k13_nothing_is_left, k14_the_plugin_page_and_pictures,
)  # fmt: skip


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--keep", action="store_true", help="leave the cluster running")
    parser.add_argument("--reuse", action="store_true", help="use the cluster an earlier --keep left")
    parser.add_argument("--no-deploy", action="store_true", help="with --reuse: what is deployed stays as it is")
    parser.add_argument("--only", default="", help="comma-separated scenario ids")
    args = parser.parse_args()
    only = {s.strip() for s in args.only.split(",") if s.strip()}
    if unknown := only - {"K0", *SCENARIOS}:  # nothing that runs is nothing that fails
        parser.error(f"no such scenario: {', '.join(sorted(unknown))}")
    outcomes: list[Outcome] = []
    try:
        if not args.reuse:
            start_cluster()
        if not args.no_deploy:
            outcomes.append(attempt("K0", "The README's steps lead to a running deployment", deploy))
        if all(o.ok for o in outcomes):
            clear()
            outcomes += attempt_all(SCENARIOS, only)
    finally:
        if not args.keep and not args.reuse:
            run("docker", "rm", "-f", "-v", NODE, ok=False)
    manifests = hashlib.sha256(run("kubectl", "kustomize", str(ROOT / "deploy/k8s")).encode()).hexdigest()[:12]
    about = f"k3s {K3S.split(':')[1]}; manifests {manifests}"
    path = report("kubernetes", "deploy/k8s on a real cluster", about, outcomes)
    print(f"{sum(o.ok for o in outcomes)}/{len(outcomes)} passed: {path}")
    return 0 if outcomes and all(o.ok for o in outcomes) else 1


if __name__ == "__main__":
    sys.exit(main())
