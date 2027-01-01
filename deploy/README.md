# Deploying Code Factory

Three ways to run Code Factory: **one Docker host** with Compose (sandboxes are sibling containers), **Kubernetes**
(each sandbox is a Pod in its own namespace), or **users' computers only**: the server runs no task, so it can be small
and stand beside other things, in Coolify for example. All run the same images:

| Image | Dockerfile | Runs | Contains |
|---|---|---|---|
| `codefactory-api` | `api.Dockerfile` | `python -m codefactory.api` (port 8080), and `python -m codefactory.store.migrate` | api, store, core, contracts. No OpenHands, Docker SDK or git (D-14) |
| `codefactory-worker` | `worker.Dockerfile` | `python -m codefactory.worker` (model proxy on 8790), and the machine gateway `python -m codefactory.worker.machines` (8782) | everything the runner needs, git, `profiles/`, the `codefactory` command's wheels for `/install.sh` |
| `codefactory-machine` | `machine.Dockerfile` | `codefactory up` on a user's computer (D-44) | the sandbox image plus `codefactory`; built after `build_machine_dist.sh` |

Both images are built with `uv sync --frozen` from `uv.lock`, run as UID 10001 and take all configuration from `CF_*`
environment variables (D-9, D-12). Nothing is read from the working directory.

The sandbox image (`sandbox-image/`) is built separately with `sandbox-image/build.sh`.

## Building the images

From the repository root:

```bash
docker build -f deploy/api.Dockerfile    -t codefactory-api:local .
docker build -f deploy/worker.Dockerfile -t codefactory-worker:local .
# If github.com/fillbeats/beats is private, give the worker build a read-only token as a BuildKit secret:
GITHUB_TOKEN=... docker build --secret id=github_token,env=GITHUB_TOKEN -f deploy/worker.Dockerfile -t codefactory-worker:local .
```

Each Dockerfile has a `<name>.Dockerfile.dockerignore` next to it, so only sources and the lock file go into the build
context. The token never reaches a layer: it lives only in the environment of the one `RUN` that fetches the beats
packages.

On the shared development machine, wrap any build or `docker compose up` in the Docker lock:
`uv run python scripts/docker_lock.py <command>`.

## Option 1: one Docker host (Compose)

```bash
cp deploy/.env.example deploy/.env      # fill in; every value in the example is a placeholder
sandbox-image/build.sh                  # the sandbox image must exist on this host
docker compose -f deploy/docker-compose.yml up -d --build
docker compose -f deploy/docker-compose.yml config   # check the file without starting anything
```

Services: `postgres` (port 5432 on 127.0.0.1), `migrate` (runs once, then exits), `api` (127.0.0.1:8080), `worker`,
`machine-gateway` (127.0.0.1:8782, only with `--profile machines`), `live-gateway` (127.0.0.1:8781, only with `--profile
live`) and `egress-proxy` (only with `--profile allowlist`).

The worker's constraints follow from the Docker driver:

- **It mounts `/var/run/docker.sock`.** That is root on the host. Use a dedicated host, and set `DOCKER_GID` in
  `deploy/.env` to the socket's group (`stat -c %g /var/run/docker.sock`).
- **It uses the host's network (`network_mode: host`).** The driver publishes each sandbox's agent-server on the
  host's `127.0.0.1` and hands that URL to the runner, so the worker must share the host's network to reach it. This
  needs a Linux host (or Docker Desktop with host networking turned on). That is also why Postgres is published on
  127.0.0.1 and the worker connects to `127.0.0.1:5432`.
- **The model proxy** (when `CF_MODEL_PROXY=true`) listens on port 8790 of Docker's bridge address (`172.17.0.1` as a
  rule), which only this host and its containers reach. Sandboxes find it as `host.docker.internal`
  (`CF_MODEL_PROXY_URL`). Where the worker cannot learn that address it listens on all of them and says so
  (`model_proxy_on_every_address`): close the port in the firewall then, or set `CF_MODEL_PROXY_BIND`.
- **Give Docker's data its own disk** (`/var/lib/docker` on a separate volume). A sandbox may write
  `CF_SANDBOX_DISK_MB` (20 GB, D-46), but that is measured every 15 seconds: until then a hostile command can use more.
  On its own disk that hurts only other sandboxes, not Postgres, the artifacts or the host. Plan at least
  `CF_WORKER_SLOTS` plus the live apps, times that limit.
- **List the host's public addresses in `CF_SANDBOX_BLOCK`** (`["203.0.113.7"]`) when the host is behind NAT or the
  worker cannot see them: a sandbox reaches a public address of its own host from inside, past your provider's
  firewall. The addresses of your other servers can go there too.
- **Live apps** (links to the web apps agents built, still running) need a wildcard domain **of their own**, for example
  `*.codefactory-apps.example`: set `CF_LIVE_URL_TEMPLATE=https://{token}.codefactory-apps.example/`, point the DNS
  record at the host, put TLS in front of 127.0.0.1:8781 (Caddy with the DNS challenge, or a Cloudflare Tunnel) and start
  with `--profile live`. Not a domain below Superfill's: the apps are code agents wrote, and browsers let pages below one
  domain set each other's cookies and send each other's sessions along (the worker logs `live.shares_a_site`). Without a
  domain the worker shares no apps (`live.off`), since the default links lead to the visitor's own computer.
- **The live gateway has a database user of its own** (D-51), since it faces the internet in front of code an agent wrote:
  it can look up live apps and move their end forward, and read no task, answer or secret. The migrations make that user
  each time they run, from `LIVE_POSTGRES_PASSWORD` (Kubernetes: `CF_LIVE_DATABASE_URL` in the Secret). When the
  database does not let its owner create users, create `codefactory_live` by hand once; the migrations then set its rights.
- **The allowlist mode** needs the egress proxy (`--profile allowlist`, built from `sandbox-image/egress-proxy/`) and
  the internal network `codefactory-sandboxes`. See WS-P's notes for the worker-side constraints.

### A server of its own, with addresses

What is missing to the steps above when Superfill runs somewhere else and users connect their own computers: TLS in front.

1. **A Linux server only for this** (the worker is root on it): 8 CPUs, 16 GB of memory and 200 GB of disk are enough for two tasks
   at once. Not the one Superfill and its database run on.
2. **Two DNS records** to its IPv4 address, one for Superfill's calls and one for machines. The live apps' domain can wait: without
   it, tasks run and show screenshots, only the link to the running app is missing.
3. **The provider's firewall** lets in 22, 80 and 443, nothing else. Not `ufw` on the server itself: its default also stops sandboxes
   from reaching the worker's model proxy (8790), unless that is allowed for Docker's networks.
4. **Caddy** on the host (`apt install caddy`), which gets the certificates by itself. `/etc/caddy/Caddyfile`:

   ```
   codefactory.example.com {
   	# Only Superfill's server, and only what Superfill calls: not /metrics.
   	@superfill {
   		remote_ip 203.0.113.10
   		path /tools/* /v1/* /healthz
   	}
   	handle @superfill {
   		reverse_proxy 127.0.0.1:8080
   	}
   	handle {
   		respond 404
   	}
   }

   machines.example.com {
   	reverse_proxy 127.0.0.1:8782
   }
   ```

5. In `deploy/.env`: `CF_MACHINE_PUBLIC_URL=https://machines.example.com`, `CF_MACHINE_TRUST_FORWARDED=true`, and both servers' addresses
   in `CF_SANDBOX_BLOCK`. Start with `--profile machines`.
6. In Superfill: `CODE_FACTORY_URL=https://codefactory.example.com`, `CODE_FACTORY_SECRET` (the same as `CF_SUPERFILL_SECRET`) and
   `INTERNAL_SERVICE_TOKEN` (the same as `CF_INTERNAL_SERVICE_TOKEN`).

The profiles `claude-acp`, `codex-acp`, `opencode-acp` and `antigravity-acp` need a bridge with somebody's login beside the worker. A
server without one offers only what it can run: `CF_USER_PROFILES=["default","smart"]`.

## Option 2: Kubernetes

The manifests in `k8s/`:

| File | What |
|---|---|
| `namespaces.yaml` | `codefactory` (services) and `codefactory-sandboxes` (one Pod per task). Both enforce Pod Security `restricted` |
| `rbac.yaml` | Service accounts for the worker and the API. The worker gets a Role in the sandbox namespace only: pods (get, list, create, delete, patch), pods/log (get), services, secrets and networkpolicies (create, delete, patch). It cannot read Secrets. A unit test checks that the Role matches exactly what the driver calls |
| `config.yaml` | ConfigMap with the non-secret `CF_*` settings |
| `secret.example.yaml` | Example Secret with placeholders (**not** applied by kustomize). Create the real one yourself |
| `sandbox-defaults.yaml` | Default-deny NetworkPolicy and a ResourceQuota (sandbox count and resources) for the sandbox namespace |
| `api.yaml` | API Deployment (2 replicas) and ClusterIP Service on port 80 |
| `worker.yaml` | Worker Deployment, and the RWX volume for artifacts |
| `migrations-job.yaml` | Alembic migrations, one Job per release (**not** in kustomize; Jobs are immutable) |
| `autoscaling/keda-scaledobject.yaml` | KEDA ScaledObject for the worker, on the job queue |
| `autoscaling/hpa.yaml` | The same with a plain HPA on an external metric (needs a metrics adapter) |
| `live-gateway.yaml` | The links to live apps: 2 replicas, and a NetworkPolicy that lets it reach only the database and the sandboxes' live port |
| `optional/live-gateway-ingress.yaml` | An example TLS ingress for it, on a wildcard domain of its own |
| `optional/egress-proxy.yaml` | The egress proxy for `CF_SANDBOX_NETWORK=allowlist` |

### Steps

```bash
# 1. Images in a registry the cluster can pull from
docker build -f deploy/api.Dockerfile -t registry.example.com/codefactory-api:0.1.0 . && docker push ...
docker build -f deploy/worker.Dockerfile -t registry.example.com/codefactory-worker:0.1.0 . && docker push ...
sandbox-image/build.sh && docker tag codefactory-sandbox:local registry.example.com/codefactory-sandbox:<tag> && docker push ...

# 2. Edit k8s/config.yaml (URLs, CF_SANDBOX_IMAGE, CF_K8S_RUNTIME_CLASS) and the image names in k8s/kustomization.yaml

# 3. Namespaces, then the Secret (keys as in secret.example.yaml)
kubectl apply -f deploy/k8s/namespaces.yaml
kubectl -n codefactory create secret generic codefactory-secrets --from-env-file=codefactory-secrets.env

# 4. Migrations, then everything else
kubectl apply -f deploy/k8s/migrations-job.yaml
kubectl -n codefactory wait --for=condition=complete job/codefactory-migrate --timeout=5m
kubectl apply -k deploy/k8s

# 5. Autoscaling: one of
kubectl apply -f deploy/k8s/autoscaling/keda-scaledobject.yaml   # KEDA installed
kubectl apply -f deploy/k8s/autoscaling/hpa.yaml                 # Prometheus + prometheus-adapter
```

On every release: build and push, delete and re-apply the migrations Job, then `kubectl apply -k deploy/k8s`.

### What a sandbox is on Kubernetes

`KubernetesSandboxProvider` (`packages/sandbox/src/codefactory/sandbox/kubernetes.py`) makes four objects per task,
all named `cf-<task>-<random>` in `CF_K8S_NAMESPACE`:

1. a **NetworkPolicy**: ingress only from worker Pods on 8000 and from the live gateway on 9000. Egress to DNS and the
   worker's model proxy (8790), plus either the internet without private and link-local ranges (`open`; this also blocks
   the cloud metadata endpoint and other in-cluster services) or only the egress proxy (`allowlist`);
2. a **Secret** with `SESSION_API_KEY`;
3. the **Pod**: UID 10001, `runAsNonRoot`, `allowPrivilegeEscalation: false`, all capabilities dropped, seccomp
   `RuntimeDefault`, no service-account token, no service links, no volumes, `CF_SANDBOX_CPUS` (2, half of it
   requested), `CF_SANDBOX_MEMORY_MB` (4 GiB, all of it requested), `CF_SANDBOX_DISK_MB` (20 GiB) of ephemeral storage,
   optional `runtimeClassName`, and `activeDeadlineSeconds` = TTL + 10 minutes (+ `CF_LIVE_MAX_S` for a live app) as a backstop
   for the reaper;
4. a ClusterIP **Service**. The runner reaches the agent-server at `http://<name>.<namespace>.svc:8000`, so the worker
   must run inside the cluster.

The NetworkPolicy and Secret are created before the Pod, so the Pod never runs without them. The Secret,
NetworkPolicy and Service carry an owner reference to the Pod: `kubectl delete pod` cleans up everything. Labels:
`codefactory.managed=true`, `codefactory.owner`, `codefactory.task_id` (hashed when a value is not a valid label
value) and `codefactory.sandbox=<name>`. The exact Docker-style label map (owner, task, created and expiry times) is in
the `codefactory.labels` annotation.

Find and clean up sandboxes by hand:

```bash
kubectl -n codefactory-sandboxes get pods -l codefactory.managed=true -L codefactory.owner,codefactory.task_id
kubectl -n codefactory-sandboxes delete pod <name>          # owner references remove the rest
```

### Cluster requirements

- **A CNI that enforces NetworkPolicy** (Calico, Cilium, and the managed equivalents). Without it the sandbox's
  network rules silently do nothing.
- **gVisor or Kata strongly recommended** for untrusted code: install the runtime on a node pool, create its
  RuntimeClass, set `CF_K8S_RUNTIME_CLASS`.
- **A process limit per Pod.** Kubernetes has no per-Pod `pids_limit` field: set the kubelet's `podPidsLimit`
  (e.g. 1024) on the sandbox nodes. Likewise, the `nofile` ulimit comes from the container runtime's default.
- **A ReadWriteMany storage class** for the worker's artifacts (`worker.yaml`). Delivery bundles are pushed after
  approval, possibly from another worker (D-15).
- **`singleProcessOOMKill: true`** in the kubelet configuration of the sandbox nodes (Kubernetes 1.32 or newer, cgroup
  v2). Without it one command over `CF_SANDBOX_MEMORY_MB`, a large build for example, ends the whole sandbox and the task
  fails with `sandbox_memory_limit`. With it only that command is killed, as on Docker, and the agent tries another way.
- Sandbox nodes big enough for a sandbox (default 2 CPU, 4 GiB) plus overhead. A dedicated node pool with a taint
  works with `KubernetesOptions(node_selector=..., tolerations=...)`.

### Autoscaling

Workers mostly wait on agents, so CPU says nothing about load. Scale on the queue instead:

- **KEDA** (`keda-scaledobject.yaml`): a `postgresql` trigger on `SELECT COUNT(*) FROM jobs`, i.e. jobs waiting
  *plus* jobs being worked on (a finished job is removed from the table). Replicas = ceil(jobs / 4); set the target
  to `CF_WORKER_SLOTS`. Counting only waiting jobs would scale busy workers down the moment the queue empties. It
  needs `KEDA_POSTGRES_CONNECTION` (a libpq URL, ideally a read-only user) in the Secret. A commented `metrics-api`
  trigger on the API's `/metrics` works without database access.
- **HPA** (`hpa.yaml`): an external metric `codefactory_jobs_pending`, from Prometheus scraping the API's `/metrics`
  through prometheus-adapter.

Scale-down is slow on purpose (one Pod per 5 minutes, after 10 minutes of low load), and a worker gets 15 minutes
(`terminationGracePeriodSeconds`) to finish or release its jobs. The sandbox ResourceQuota is the hard ceiling,
whatever the number of workers.

### Warm pool

`CF_WARM_POOL_SIZE=N` keeps N ready sandboxes per worker (`codefactory.sandbox.warm_pool.WarmPoolProvider`). A task
whose sandbox spec matches the pool's (same image, resources, network, env) gets one immediately; the pool then refills
in the background. They are made for the default profile (a native CLI profile in allow-list mode needs other hosts). With
Docker sandboxes it needs `CF_PACKAGE_CACHE=false`: a task with a package cache of its own cannot use a sandbox that
already runs, so the worker keeps no pool then and says so (`warm_pool_off`). Pooled sandboxes have the owner label `pool` until handed over; on Kubernetes their labels are then
rewritten to the real owner and task. The pool's sandboxes count against the ResourceQuota: size the quota for
`workers × (CF_WORKER_SLOTS + CF_WARM_POOL_SIZE)`.

## Option 3: users' computers only (Coolify)

Tasks run where `codefactory up` runs, and nowhere else (D-85). The server keeps the tasks, lets the computers connect,
passes their questions on to the models and pushes what users approve. It starts no sandbox, so nothing on it gets the
Docker socket. `docker-compose.laptops.yml` is for a server that Coolify manages and Superfill already runs on.

1. **DNS:** `machines.<your domain>` → the server, straight to it (Cloudflare: "DNS only"). Behind another proxy all computers
   have that one's address, and share one limit on failed attempts.
2. **Coolify:** a new resource from this repository, in Superfill's project and on the same server. Build Pack
   **Docker Compose**, Base Directory `/deploy`, Docker Compose Location `/docker-compose.laptops.yml`.
3. **Domain:** only for `codefactory-machines`: `https://machines.<your domain>:8782`. The port is the container's; the
   address stays without it. The others get none. Leave "Connect to predefined network" off: the API joins
   Superfill's network by itself, and the database must not.
4. **Environment variables.** The secrets have no `CF_` in front here. Coolify gives every container every variable, and under
   these names a process gets only those the file hands it.

   ```bash
   POSTGRES_PASSWORD=          # letters and digits: openssl rand -hex 24
   SUPERFILL_SECRET=           # openssl rand -hex 32; Superfill's CODE_FACTORY_SECRET
   SUPERFILL_SERVICE_TOKEN=    # openssl rand -hex 32; Superfill's INTERNAL_SERVICE_TOKEN
   VIZHI_API_KEY=              # a token of its own for Code Factory; empty when users bring their own (below)
   CF_VIZHI_BASE_URL=          # the host of the Vizhi API, https://…
   CF_SUPERFILL_URL=https://superfill.example.com
   CF_MACHINE_PUBLIC_URL=https://machines.example.com
   CF_MACHINE_SANDBOX_IMAGE=ghcr.io/fillbeats/codefactory-sandbox:v0.2.1
   ```

   Coolify does not deploy while a required one is empty. Turn "Available at Buildtime" off for the secrets: no build needs them.
5. **Superfill's variables:** `CODE_FACTORY_URL=http://codefactory-api:8080`, `CODE_FACTORY_SECRET` and
   `INTERNAL_SERVICE_TOKEN` as above. Then deploy it again.
6. **Try it:** `https://machines.<your domain>/healthz` says ok, and Superfill's plugin page shows Code Factory's settings.

Where Superfill's network is not called `coolify`, set `SUPERFILL_NETWORK`. For users' own Vizhi tokens (D-101) add
`USER_TOKENS_KEY` and `CF_USER_TOKENS_PUBLIC_KEY`, the pair from `cf secrets keygen --user-tokens`. With them `VIZHI_API_KEY`
may stay empty: then each user saves a token on the plugin page before their first task, and the server pays for none.
Without either, Coolify deploys but no task gets a model.

The tasks and the changes waiting for approval are in two volumes, `pgdata` and `artifacts`: Coolify asks about them when the resource
is deleted, and does not back them up by itself.

Without Coolify, with TLS in front of `codefactory-machines`: the same variables in `deploy/.env`, a network for Superfill and
`docker compose -f deploy/docker-compose.laptops.yml up -d --build`.

Do not use `docker-compose.yml` in Coolify: it keeps secrets from a process by giving it an empty one, and Coolify puts the real
one back. Its worker also has the server's Docker, and with it Superfill and everything else there.

## The machine gateway (D-44)

Users' own computers connect to it, so it is the one part that faces the internet:

- Run it with the worker image (`k8s/machine-gateway.yaml`, Compose service `machine-gateway`); it shares the
  artifacts volume with the workers (a machine's bundle lands there and a worker pushes it after approval).
- Publish it only over TLS (`k8s/optional/machine-gateway-ingress.yaml`; WebSockets with long read timeouts) and set
  `CF_MACHINE_PUBLIC_URL` to exactly that `https://` address: machines sign every connection to it and refuse others.
  Set `CF_MACHINE_TRUST_FORWARDED=true` behind a proxy that sets `X-Forwarded-For` or adds to it (the last entry counts),
  with Compose too: otherwise all machines share the proxy's address and its limits.
- With Compose it is off until it has that address: set it in `deploy/.env` and start with `--profile machines`.
- It needs what a worker needs for a task (database, `CF_SUPERFILL_URL` + `CF_INTERNAL_SERVICE_TOKEN` for GitHub
  tokens, the profiles' model settings for its model proxy), but no Docker or Kubernetes access, and not
  `CF_VAULT_KEY`: users' workspace secrets never go to a machine. With users' own Vizhi tokens on (D-101) it needs
  `CF_USER_TOKENS_KEY`: the token stays in its model proxy, the machine gets one for its task.
- One replica (`Recreate`): during a rollout machines reconnect by themselves and their tasks continue.
- Push `codefactory-machine` (`machine.Dockerfile`) where users can pull it and set `CF_MACHINE_IMAGE`; the plugin
  page shows the commands with it. The same for the sandbox image and `CF_MACHINE_SANDBOX_IMAGE`: a machine in Docker mode
  downloads it (about 2 GB, once). Unset, it is `CF_SANDBOX_IMAGE`, which users often cannot reach.

## Status

Both deployments are proven on throwaway hosts by `evals/deployments/` (D-49, D-50): Compose on a Linux server with a
Docker of its own, Kubernetes on a k3s cluster. Each harness follows this file's steps, runs tasks with a scripted model
and attacks the deployment from inside and outside; run them after changing anything here. Not proven yet: a managed
cluster with several nodes and a ReadWriteMany volume, gVisor or Kata, KEDA, and an ingress controller in front.

Users' computers only is proven by `evals/deployments/laptops.py`: the file changed as Coolify changes it (after its source, not
with Coolify itself), behind the proxy it runs, with stand-ins for Superfill and GitHub, from the first connection to the
pull request and through an update.
