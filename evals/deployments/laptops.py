"""The "users' computers only" deployment (D-85) as Coolify runs it, on a throwaway server, with a user's computer.

    uv run python evals/deployments/laptops.py                  # a new server, all of it (~5 min)
    uv run python evals/deployments/laptops.py --keep           # leave the server (cf-host) running
    uv run python evals/deployments/laptops.py --reuse --only L4

Needs Docker and the images docker:29-dind, traefik:v3.6, postgres:16-alpine and
codefactory-{api,worker,machine}:local. ``deploy/docker-compose.laptops.yml`` is changed the way Coolify changes it
(``as_coolify``, after its bootstrap/helpers/parsers.php) and stands behind the proxy Coolify runs. Superfill, GitHub
and the model are stand-ins, so it costs nothing. Writes results/<date>-laptops.md. Exit code 1 when a scenario fails.
"""

from __future__ import annotations

import argparse
import io
import json
import re
import sys
import tarfile
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import compose as server
import yaml
from common import (
    GET,
    IMAGES,
    REACH,
    ROOT,
    SECRET,
    TERMINAL,
    Outcome,
    attempt,
    attempt_all,
    call_tool,
    check,
    compare_reach,
    load_images,
    numbered,
    report,
    run,
    signed_and_not,
    wait_for,
)
from compose import HOST, LAPTOP, OUTSIDE, address, on_host
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from codefactory.store.user_tokens import new_keys

FILE = "docker-compose.laptops.yml"
UUID = "k8w0cs4ggk0ckgo4s8co4ssw"  # what Coolify calls the application, its project and its network
PROXY = "coolify-proxy"
TRAEFIK = "traefik:v3.6"
SUPERFILL, GITHUB, MACHINES = "superfill.example.com", "github.example.com", "machines.example.com"
STAND_IN = "superfill"  # its container, in the network "coolify"
MACHINE = "codefactory-machine:harness"
OWN = ("codefactory-api", "codefactory-worker", "codefactory-machines")
CA = "/tmp/ca.crt"  # noqa: S108 - in a throwaway container
SECRETS = {
    "POSTGRES_PASSWORD": "throwaway0database0password",
    "SUPERFILL_SECRET": SECRET,
    "SUPERFILL_SERVICE_TOKEN": "throwaway-service-token",
    "VIZHI_API_KEY": "throwaway-model-key",
    "USER_TOKENS_KEY": "",
}
# Which process may know which secret, wherever it stands: its environment and its database address.
ALLOWED = {
    "codefactory-postgres": {"POSTGRES_PASSWORD"},
    "codefactory-migrate": {"POSTGRES_PASSWORD"},
    "codefactory-api": {"POSTGRES_PASSWORD", "SUPERFILL_SECRET"},
    "codefactory-worker": {"POSTGRES_PASSWORD", "SUPERFILL_SERVICE_TOKEN"},
    "codefactory-machines": {"POSTGRES_PASSWORD", "SUPERFILL_SERVICE_TOKEN", "VIZHI_API_KEY"},
}
state: dict[str, Any] = {}


# ----------------------------------------------------------------------------------------------- as Coolify does it


def variables() -> dict[str, str]:
    """The variables the README says to set in Coolify, with values for this harness."""
    values = {
        **SECRETS,
        "CF_VIZHI_BASE_URL": "https://vizhi.example.com",
        "CF_SUPERFILL_URL": f"https://{SUPERFILL}",
        "CF_MACHINE_PUBLIC_URL": f"https://{MACHINES}",
        "CF_MACHINE_SANDBOX_IMAGE": "ghcr.io/fillbeats/codefactory-sandbox:v0.2.1",
    }
    text = (ROOT / "deploy/README.md").read_text()
    block = next(part for part in text.split("```") if "SUPERFILL_SERVICE_TOKEN=" in part)
    named = set(re.findall(r"^ *([A-Z_]+)=", block, re.M))
    check(named == set(values) - {"USER_TOKENS_KEY"}, f"the README names {sorted(named)}")
    return {
        **{name: value for name, value in values.items() if name in named},
        # Only for this harness: the scripted model, and a GitHub of its own.
        "CF_DEFAULT_PROFILE": "mock",
        "CF_USER_PROFILES": '["mock","default","smart"]',
        "CF_MOCK_MODEL_URL": "http://127.0.0.1:8899",
        "CF_MOCK_MODEL_KEY": "x",
        "CF_GITHUB_GIT_URL": f"https://{GITHUB}",
        "CF_GITHUB_API_URL": f"https://{GITHUB}",
    }


def as_coolify(text: str, env: dict[str, str]) -> str:
    """The file as Coolify starts it: names, networks and labels of its own, its ``.env`` for every service, and the
    value back where the file has an empty one."""
    doc = yaml.safe_load(text)
    stamp = f"{datetime.now(UTC):%Y%m%dT%H%M%S}"
    for name, service in doc["services"].items():
        service["container_name"] = f"{name}-{UUID}-{stamp}"
        service["env_file"] = [".env"]
        given = service.get("environment") or {}
        service["environment"] = {
            **{key: env.get(key, "") if value == "" else value for key, value in given.items()},
            "COOLIFY_CONTAINER_NAME": service["container_name"],
        }
        networks = service.get("networks") or []
        service["networks"] = {**(networks if isinstance(networks, dict) else dict.fromkeys(networks)), UUID: None}
        service.setdefault("restart", "unless-stopped")
        service["labels"] = {"coolify.managed": "true"}
    label = f"https-0-{UUID}-codefactory-machines"
    doc["services"]["codefactory-machines"]["labels"] |= {
        "traefik.enable": "true",
        "traefik.http.middlewares.gzip.compress": "true",
        f"traefik.http.routers.{label}.rule": f"Host(`{MACHINES}`) && PathPrefix(`/`)",
        f"traefik.http.routers.{label}.entryPoints": "https",
        f"traefik.http.routers.{label}.service": label,
        f"traefik.http.routers.{label}.middlewares": "gzip",
        f"traefik.http.routers.{label}.tls": "true",
        f"traefik.http.services.{label}.loadbalancer.server.port": "8782",
        "traefik.docker.network": UUID,
    }
    doc["networks"][UUID] = {"name": UUID, "external": True}
    for name in list(doc["volumes"]):
        doc["volumes"][name] = {"name": f"{UUID}_{name}"}
    return yaml.safe_dump(doc, sort_keys=False)


def coolify(*args: str, ok: bool = True) -> str:
    return on_host("docker", "compose", "--env-file", "/srv/deploy/.env", "--project-name", UUID,
                   "--project-directory", "/srv/deploy", "-f", f"/srv/deploy/{FILE}", *args, ok=ok)  # fmt: skip


def write(path: str, text: str) -> None:
    on_host("sh", "-c", f"umask 077; cat > {path}", stdin=text)


def certificates() -> dict[str, str]:
    """A certificate authority of the harness, and its certificate for the three names."""
    now = datetime.now(UTC)

    def made(
        subject: str, key: ec.EllipticCurvePrivateKey, by: str, signer: ec.EllipticCurvePrivateKey, ca: bool
    ) -> str:
        names = [x509.DNSName(n) for n in (SUPERFILL, GITHUB, MACHINES)]
        cert = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, subject)]))
            .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, by)]))
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=30))
            .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(signer.public_key()), critical=False)
        )
        if ca:
            usage = {
                n: n in ("key_cert_sign", "crl_sign")
                for n in ("digital_signature", "content_commitment", "key_encipherment", "data_encipherment",
                          "key_agreement", "key_cert_sign", "crl_sign", "encipher_only", "decipher_only")
            }  # fmt: skip
            cert = cert.add_extension(x509.KeyUsage(**usage), critical=True)
        else:
            cert = cert.add_extension(x509.SubjectAlternativeName(names), critical=False)
        return cert.sign(signer, hashes.SHA256()).public_bytes(serialization.Encoding.PEM).decode()

    root, leaf = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    pem = leaf.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    return {
        "ca": made("Harness", root, "Harness", root, True),
        "cert": made(MACHINES, leaf, "Harness", root, False),
        "key": pem.decode(),
    }


def trusting(image: str, ca: str, user: str) -> bytes:
    """What ``docker build -`` reads to make an image that trusts the harness's authority."""
    files = {
        "ca.crt": ca,
        "Dockerfile": f"FROM {image}\nUSER root\nCOPY ca.crt /usr/local/share/ca-certificates/harness.crt\n"
        "RUN update-ca-certificates\nENV SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt\n"
        f"USER {user}\n",
    }
    packed = io.BytesIO()
    with tarfile.open(fileobj=packed, mode="w") as tar:
        for name, text in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(text.encode())
            tar.addfile(info, io.BytesIO(text.encode()))
    return packed.getvalue()


def around_it(pems: dict[str, str]) -> None:
    """What is on the server before: Coolify's network and proxy, Superfill, and somebody else's database."""
    on_host("docker", "network", "create", "coolify")
    on_host("docker", "network", "create", UUID)
    on_host("mkdir", "-p", "/srv/dynamic")
    routes = {
        "http": {
            "routers": {
                "stand-in": {
                    "rule": f"Host(`{SUPERFILL}`) || Host(`{GITHUB}`)",
                    "entryPoints": ["https"],
                    "service": "stand-in",
                    "tls": {},
                }
            },
            "services": {"stand-in": {"loadBalancer": {"servers": [{"url": f"http://{STAND_IN}:80"}]}}},
        },
        "tls": {"certificates": [{"certFile": "/dynamic/tls.crt", "keyFile": "/dynamic/tls.key"}]},
    }
    write("/srv/dynamic/tls.crt", pems["cert"])
    write("/srv/dynamic/tls.key", pems["key"])
    write("/srv/dynamic/routes.yml", yaml.safe_dump(routes))
    names = [f"--network-alias={name}" for name in (SUPERFILL, GITHUB, MACHINES)]
    on_host("docker", "run", "-d", "--name", PROXY, "--network", "coolify", *names, "-p", "80:80", "-p", "443:443",
            "-v", "/var/run/docker.sock:/var/run/docker.sock:ro", "-v", "/srv/dynamic:/dynamic:ro", TRAEFIK,
            "--entrypoints.http.address=:80", "--entrypoints.https.address=:443",
            "--entryPoints.https.http2.maxConcurrentStreams=250", "--providers.file.directory=/dynamic/",
            "--providers.docker=true", "--providers.docker.exposedbydefault=false")  # fmt: skip
    aliases = [f"--alias={name}" for name in (SUPERFILL, GITHUB, MACHINES)]
    on_host("docker", "network", "connect", *aliases, UUID, PROXY)
    script = (ROOT / "evals/deployments/outside_world.py").read_text()
    on_host("docker", "run", "-d", "--name", STAND_IN, "--network", "coolify", "--user", "0", IMAGES["worker"],
            "python", "-c", script)  # fmt: skip
    on_host("docker", "run", "-d", "--name", "someone-elses", "--network", "coolify", "--network-alias", "postgres",
            IMAGES["api"], "python", "-m", "http.server", "5432", "--directory", "/tmp")  # noqa: S108  # fmt: skip


def containers() -> dict[str, dict[str, Any]]:
    """The application's containers by service, as ``docker inspect`` describes them."""
    ids = on_host("docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={UUID}").split()
    found = json.loads(on_host("docker", "inspect", *ids)) if ids else []
    return {c["Config"]["Labels"]["com.docker.compose.service"]: c for c in found}


def start(env: dict[str, str] | None = None) -> None:
    """Deploy, with other variables than the ones set so far when ``env`` is given."""
    if env is not None:
        write("/srv/deploy/.env", "\n".join(f"{k}='{v}'" for k, v in env.items()))
    write(f"/srv/deploy/{FILE}", as_coolify((ROOT / "deploy" / FILE).read_text(), env or variables()))
    coolify("up", "-d", "--no-build")

    def up() -> bool:
        now = containers()
        states = {name: now[name]["State"] for name in OWN if name in now}
        state["now"] = {name: (s["Status"], (s.get("Health") or {}).get("Status")) for name, s in states.items()}
        return len(states) == len(OWN) and all(
            s["Status"] == "running" and (s.get("Health") or {"Status": "healthy"})["Status"] == "healthy"
            for s in states.values()
        )

    wait_for("every service runs", up, 90)
    time.sleep(6)
    restarts = {name: containers()[name]["RestartCount"] for name in OWN}
    check(up() and not any(restarts.values()), f"restarts {restarts}: {coolify('logs', '--tail', '15', ok=False)}")


def deploy() -> str:
    """The README's Coolify steps lead to a running deployment, and without a required variable to none"""
    load_images(HOST, ["docker", "load"], [IMAGES["api"], IMAGES["worker"], "postgres:16-alpine", TRAEFIK])
    pems = certificates()
    state["ca"] = pems["ca"]
    around_it(pems)
    for kind in ("api", "worker"):
        packed = trusting(IMAGES[kind], pems["ca"], "10001:10001")
        on_host("docker", "build", "-q", "-t", f"codefactory-{kind}:laptops", "-", stdin=packed)
    packed = trusting(server.MACHINE, pems["ca"], "root")
    run("docker", "build", "-q", "-t", MACHINE, "-", stdin=packed)
    run("docker", "exec", HOST, "mkdir", "-p", "/srv/deploy")
    env = variables()
    source = (ROOT / "deploy" / FILE).read_text()
    write(f"/srv/deploy/{FILE}", source)
    required = sorted(set(re.findall(r"\$\{([A-Z_]+):\?", source)))
    for missing in required:
        write("/srv/deploy/.env", "\n".join(f"{k}='{v}'" for k, v in env.items() if k != missing))
        said = coolify("config", "--quiet", ok=False)
        check(missing in said, f"without {missing} it says: {said[:300]}")
    write("/srv/deploy/.env", "\n".join(f"{k}='{v}'" for k, v in env.items()))
    said = coolify("config", "--quiet", ok=False)
    check(not said.strip(), f"compose config says: {said[:400]}")
    start()
    run("docker", "exec", "-i", OUTSIDE, "sh", "-c", f"cat > {CA}", stdin=pems["ca"])
    line = f"{address(HOST)} {MACHINES}"
    run("docker", "exec", "-u", "0", OUTSIDE, "sh", "-c", f"echo '{line}' >> /etc/hosts")
    return f"all healthy; refused without each of {len(required)} variables"


# --------------------------------------------------------------------------------------------------------- helpers


def ask(tool: str, headers: str, script: str) -> str:
    """A tool call as Superfill's server makes it: from the network they share, by the name of the service."""
    where = ("codefactory-api", "8080", f"/tools/{tool}")
    return on_host("docker", "exec", "-i", STAND_IN, "python", "-", *where, *headers.split(), stdin=script)


def tool(name: str, given: dict[str, Any] | None = None) -> dict[str, Any]:
    said = call_tool(ask, name, given)
    check(said.startswith("200"), f"{name}: {said[:300]}")
    return json.loads(said[4:])


def seen() -> dict[str, list[Any]]:
    script = GET.replace("[:4000]", "")
    said = on_host("docker", "exec", "-i", STAND_IN, "python", "-", "127.0.0.1", "80", "/seen", stdin=script)
    return json.loads(said[4:])


def from_outside(path: str) -> str:
    script = "import ssl\n" + GET.replace(*server.AS_HTTPS)
    return run("docker", "exec", "-i", OUTSIDE, "python", "-", MACHINES, "443", path, stdin=script)


def reach(container: str, *targets: str) -> dict[str, bool]:
    ask_from = ("docker", "exec", "-i", container, "python", "-", *targets)
    return json.loads(run(*ask_from, stdin=REACH) if container == OUTSIDE else on_host(*ask_from, stdin=REACH))


def connected() -> str:
    """A user's computer with ``codefactory up`` running; its id."""

    def online() -> bool:
        listed = tool("list_machines")["data"]["machines"]
        return any(m["id"] == state["machine"] and m["online"] for m in listed)

    if "machine" not in state:
        for old in tool("list_machines")["data"]["machines"]:  # of an earlier run on this server
            tool("revoke_machine", {"machine_id": old["id"]})
        state["machine"] = server.laptop(ask, state["ca"], (SUPERFILL, GITHUB, MACHINES), trusting=MACHINE)
        start_model()
    try:
        wait_for("the user's computer is connected", online, 60, 2)
    except AssertionError as error:
        logs = run("docker", "logs", "--tail", "20", LAPTOP, ok=False)
        raise type(error)(f"{error}: {logs[-700:]}") from None
    return state["machine"]


def start_model() -> None:
    """The scripted model, where the machine gateway asks it."""
    name = containers()["codefactory-machines"]["Name"].strip("/")
    script = (ROOT / "evals/deployments/in_worker.py").read_text()
    on_host("docker", "exec", "-i", name, "sh", "-c", "cat > /tmp/in_worker.py", stdin=script)
    on_host("docker", "exec", "-d", name, "sh", "-c", "exec python /tmp/in_worker.py model > /tmp/model.log 2>&1")


def ended(task: str, *, seconds: float = 180) -> dict[str, Any]:
    def now() -> dict[str, Any] | None:
        data = tool("get_task", {"task_id": task})["data"]
        return data if data["status"] in TERMINAL else None

    return wait_for(f"task {task} ends", now, seconds, 2)


# ------------------------------------------------------------------------------------------------------- scenarios


def l1_who_reaches_what() -> str:
    """Superfill's network reaches the API and nothing else, the internet only the machine gateway."""
    boxes = {
        name: {net: at["IPAddress"] for net, at in c["NetworkSettings"]["Networks"].items()}
        for name, c in containers().items()
    }
    check([n for n, nets in boxes.items() if "coolify" in nets] == ["codefactory-api"], f"in coolify: {boxes}")
    ports = {"codefactory-postgres": 5432, "codefactory-worker": 8790, "codefactory-machines": 8782}
    closed = {f"{ip}:{port}": False for name, port in ports.items() for ip in boxes[name].values() if ip}
    wanted = {"codefactory-api:8080": True, "codefactory-postgres:5432": False, **closed}
    compare_reach(reach(STAND_IN, *wanted), wanted, "Superfill's network")
    host = address(HOST)
    wanted = {f"{host}:443": True, **{f"{host}:{port}": False for port in (5432, 8080, 8781, 8782, 8790)}}
    compare_reach(reach(OUTSIDE, *wanted), wanted, "the internet")
    published = {n: c["HostConfig"]["PortBindings"] for n, c in containers().items() if c["HostConfig"]["PortBindings"]}
    check(not published, f"published: {published}")
    check(from_outside("/healthz").startswith("200"), "the machine gateway does not answer")
    check(from_outside("/install.sh").startswith("200"), "no installer")
    refused = from_outside("/tools/list_tasks")
    check(refused.startswith("404"), f"the API behind the machines' name: {refused[:200]}")
    return signed_and_not(ask)


def l2_each_has_only_its_secrets() -> str:
    """Though Coolify gives every variable to every container, each process has only the secrets it needs."""
    for name, c in containers().items():
        given = "\n".join(c["Config"]["Env"])
        known = {secret for secret, value in SECRETS.items() if value and value in given}
        check(known == ALLOWED[name], f"{name} knows {sorted(known)}, not {sorted(ALLOWED[name])}")
        if name == "codefactory-postgres":
            continue
        shut = c["HostConfig"]
        check(shut["ReadonlyRootfs"] and shut["CapDrop"] == ["ALL"], f"{name} is not shut in: {shut}")
        check("no-new-privileges:true" in shut["SecurityOpt"], f"{name}: {shut['SecurityOpt']}")
        check(not any("docker.sock" in str(m) for m in c["Mounts"]), f"{name} has the Docker socket")
        check(c["Config"]["User"] == "10001:10001", f"{name} runs as {c['Config']['User']}")
    return f"{len(ALLOWED)} containers, no Docker socket"


def l3_without_a_computer() -> str:
    """Before a computer is connected a task is not taken, and the answer says what to do."""
    said = tool("create_task", {"repository": "acme/site", "task": "Make a small site. SCRIPT=slow"})
    check(not said["ok"] and said["code"] == "no_machine", f"it says {said}")
    return said["message"]


def l4_a_task_and_its_pull_request() -> str:
    """A task runs on the user's computer; after their approval the worker, which has no Docker, pushes it."""
    machine = connected()
    said = tool("create_task", {"repository": "acme/site", "task": "Make a small site. SCRIPT=slow"})
    check(said["ok"], f"create_task: {said}")
    task = said["data"]["task_id"]
    ready = ended(task)
    check(ready["status"] == "awaiting_approval", f"it is {ready['status']}: {json.dumps(ready)[:700]}")
    check(["acme/site", "push"] not in seen()["tokens"], "a token to push before the approval")
    check(not seen()["pushes"], "something was pushed before the approval")
    check(tool("approve_task", {"task_id": task})["ok"], "approve_task")
    done = wait_for("the push", lambda: (d := ended(task))["status"] != "awaiting_approval" and d, 60, 2)
    check(done["status"] == "succeeded", f"it is {done['status']}: {json.dumps(done)[:700]}")
    now = seen()
    check(len(now["pushes"]) == 1 and len(now["pull_requests"]) == 1, f"pushed: {now}")
    check(now["tokens"].count(["acme/site", "push"]) == 1, f"tokens: {now['tokens']}")
    state["task"] = task
    return f"on {machine[:8]}, then one push and pull request #1"


def l5_it_stays_connected() -> str:
    """The user's computer stays connected through the proxy, and its own address is the one that counts."""
    connected()
    time.sleep(50)  # past two missed heartbeats
    connected()
    logs = run("docker", "logs", LAPTOP, ok=False)
    check(logs.count("Connected") == 1, f"it did not stay connected: {logs[-500:]}")
    said = coolify("logs", "codefactory-machines", ok=False)
    check("machine_proxy_not_trusted" not in said, "the gateway does not know the proxy")
    return "50 s, one connection"


def l6_an_update() -> str:
    """Coolify deploys a new version: everything is there, and the user's computer comes back by itself."""
    connected()
    before = {name: c["Id"] for name, c in containers().items() if name in OWN}
    start()
    after = {name: c["Id"] for name, c in containers().items() if name in OWN}
    check(all(before[name] != after[name] for name in OWN), "nothing was replaced")
    start_model()
    connected()
    if "task" in state:
        check(tool("get_task", {"task_id": state["task"]})["data"]["status"] == "succeeded", "the task is gone")
    again = tool("create_task", {"repository": "acme/site", "task": "Make a small site. SCRIPT=slow"})
    check(again["ok"], f"create_task: {again}")
    check(ended(again["data"]["task_id"])["status"] == "awaiting_approval", "no task after the update")
    tool("cancel_task", {"task_id": again["data"]["task_id"]})
    return "tasks kept, connected again, a new task done"


def l7_quiet_and_small() -> str:
    """Nothing in the logs is a warning or an error, and it needs little memory."""
    wrong: list[str] = []
    for name in OWN:
        for line in coolify("logs", "--no-log-prefix", name, ok=False).splitlines():
            try:
                level = json.loads(line).get("level", "info")
            except (ValueError, AttributeError):
                level = "error" if "Traceback" in line else "info"
            # What the scripted model costs is not known, and need not be.
            if level not in ("info", "debug") and "model_proxy_prices_unknown" not in line:
                wrong.append(f"{name}: {line[:300]}")
    check(not wrong, f"{len(wrong)} lines: {' '.join(wrong[:4])}")
    names = [c["Name"].strip("/") for c in containers().values() if c["State"]["Running"]]
    used = on_host("docker", "stats", "--no-stream", "--format", "{{.Name}} {{.MemUsage}}", *names).splitlines()
    return ", ".join(re.sub(rf"-{UUID}\S*", "", line).split(" / ")[0] for line in sorted(used))


def l8_each_user_pays_their_own() -> str:
    """Without a key of the server's, a task needs the user's own saved token, and runs with it."""
    connected()
    private, public = new_keys()
    env = {
        **variables(),
        "VIZHI_API_KEY": "",
        "USER_TOKENS_KEY": private,
        "CF_USER_TOKENS_PUBLIC_KEY": public,
        # The scripted model where Vizhi would be: only a Vizhi profile takes a user's own token.
        "CF_VIZHI_BASE_URL": "http://127.0.0.1:8899",
        "CF_DEFAULT_PROFILE": "default",
    }
    start(env)
    start_model()
    connected()
    asked = {"repository": "acme/site", "task": "Make a small site. SCRIPT=slow"}
    said = tool("create_task", asked)
    check(said["ok"], f"create_task: {said}")
    without = ended(said["data"]["task_id"])
    check(without["status"] == "failed" and "Vizhi token" in json.dumps(without), f"without a token: {without}")
    saved = tool("save_settings", {"values": {"vizhi_token": "vz_live_throwaway0users0own0token"}})
    check(saved["ok"], f"save_settings: {saved}")
    said = tool("create_task", asked)
    check(said["ok"], f"create_task: {said}")
    ready = ended(said["data"]["task_id"])
    check(ready["status"] == "awaiting_approval", f"with a token it is {json.dumps(ready)[:700]}")
    tool("cancel_task", {"task_id": said["data"]["task_id"]})
    return "no server key: refused without a token, done with the user's own"


SCENARIOS = numbered(
    l1_who_reaches_what, l2_each_has_only_its_secrets, l3_without_a_computer, l4_a_task_and_its_pull_request,
    l5_it_stays_connected, l6_an_update, l7_quiet_and_small,
    l8_each_user_pays_their_own,
)  # fmt: skip


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--keep", action="store_true", help="leave the server running")
    parser.add_argument("--reuse", action="store_true", help="use the server an earlier --keep left, as it is")
    parser.add_argument("--only", default="", help="comma-separated scenario ids")
    args = parser.parse_args()
    only = {s.strip() for s in args.only.split(",") if s.strip()}
    if unknown := only - {"L0", *SCENARIOS}:  # nothing that runs is nothing that fails
        parser.error(f"no such scenario: {', '.join(sorted(unknown))}")
    outcomes: list[Outcome] = []
    try:
        if args.reuse:
            state["ca"] = run("docker", "exec", OUTSIDE, "cat", CA)
        else:
            server.start_server()
            outcomes.append(attempt("L0", " ".join((deploy.__doc__ or "").split()), deploy))
        if all(o.ok for o in outcomes):
            outcomes += attempt_all(SCENARIOS, only)
    finally:
        if not args.keep:
            run("docker", "rm", "-f", "-v", HOST, OUTSIDE, LAPTOP, ok=False)
            run("docker", "image", "rm", MACHINE, ok=False)
    path = report("laptops", f"deploy/{FILE} as Coolify runs it", "docker:29-dind as the server", outcomes)
    print(f"{sum(o.ok for o in outcomes)}/{len(outcomes)} passed: {path}")
    return 0 if outcomes and all(o.ok for o in outcomes) else 1


if __name__ == "__main__":
    sys.exit(main())
