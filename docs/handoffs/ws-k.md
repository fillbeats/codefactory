# WS-K hand-off: scale (step 6)

Branch `ws-k-scale`, folder `cf-k`, based on `bab344d` (foundation for steps 2-6). Not pushed.

## Status

| Item (brief 02 §3 WS-K) | State |
|---|---|
| 1. `KubernetesSandboxProvider` | **Done.** Tested against a fake API server only. **Not run on a real cluster.** |
| 2. `WarmPoolProvider(inner, size)` | **Done**, tested with `FakeSandboxProvider` (and a relabel-capable fake). |
| 3. `deploy/`: Dockerfiles, compose, k8s manifests, README | **Done.** Compose validated with `docker compose config`; manifests parsed and cross-checked in tests; the api image was built once and smoke-tested. The worker image was not built. |
| 4. Tests | `make check` passes: ruff, pyright strict (0 errors), import-linter (4 kept), 473 unit tests. |

## What is where

| Path | What |
|---|---|
| `packages/sandbox/src/codefactory/sandbox/kubernetes.py` | `KubernetesSandboxProvider`, `KubernetesOptions`, `PeerSelector`, `EgressProxy`, and the object builders (`build_pod`, `build_secret`, `build_service`, `build_network_policy`), `pod_progress`, `label_value`, `sandbox_name` |
| `packages/sandbox/src/codefactory/sandbox/kubernetes_config.py` | `load_kube_config()`: in-cluster service account first, then `KUBECONFIG` / `~/.kube/config`. Supports token, `tokenFile`, client certs (file or `-data`) and `exec` plugins that return tokens. `KubeConfig.client()` gives an `httpx.AsyncClient` |
| `packages/sandbox/src/codefactory/sandbox/warm_pool.py` | `WarmPoolProvider`, `SupportsRelabel` (runtime-checkable protocol), `spec_matches`, `POOL_OWNER = "pool"` |
| `packages/sandbox/src/codefactory/sandbox/factory.py` | `sandbox_provider_from_settings(settings)` (Docker or Kubernetes, in a warm pool when `CF_WARM_POOL_SIZE` > 0) and `pool_spec(settings)`. For the composition root |
| `packages/sandbox/tests/fake_kube.py` | In-memory Kubernetes API for `httpx.MockTransport`: stores the exact objects, merge patches, label-selector lists, owner-reference GC, request log, RBAC verbs used |
| `packages/sandbox/tests/test_kubernetes_provider.py` (35), `test_kubernetes_config.py` (15), `test_warm_pool.py` (13), `test_deploy_manifests.py` (11) | Tests |
| `deploy/api.Dockerfile`, `deploy/worker.Dockerfile` (+ `.dockerignore` for each) | uv multi-stage builds, `--frozen --no-dev --no-editable --package <app>`, UID 10001, `CMD python -m codefactory.{api,worker}`. The worker image adds git and `profiles/`, and takes an optional BuildKit secret `github_token` for the beats git dependency |
| `deploy/docker-compose.yml`, `deploy/.env.example` | postgres, migrate (one shot), api, worker (Docker socket, host network), egress-proxy (profile `allowlist`) |
| `deploy/k8s/` | namespaces, rbac, config, secret.example (not applied), sandbox-defaults (default-deny + ResourceQuota), api, worker (+ RWX PVC), migrations-job, kustomization, `autoscaling/keda-scaledobject.yaml`, `autoscaling/hpa.yaml`, `optional/egress-proxy.yaml` |
| `deploy/README.md` | How to build, run with compose, deploy to Kubernetes, cluster requirements, autoscaling, warm pool |

Also changed: `packages/sandbox/pyproject.toml` gets `httpx>=0.28` and `pyyaml>=6.0` (both already in the lock through
other packages), so `uv.lock` changed by 4 lines. I did not edit `docker_provider.py` or `sandbox/__init__.py`.
`kubernetes.py` imports `DEFAULT_ENV` and `build_labels` from `docker_provider.py`, so both drivers build the same
labels.

## How it behaves

**Kubernetes driver.** Every sandbox is four objects named `cf-<task, DNS-safe>-<6 hex>` in `CF_K8S_NAMESPACE`. They
are created in this order: NetworkPolicy, Secret (`SESSION_API_KEY`), Pod, Service. Then the Secret and
NetworkPolicy are merge-patched with an owner reference to the Pod (the Service is created with one). If any step fails
or is cancelled, everything made so far is deleted (shielded clean-up). `wait_ready` polls the Pod, fails fast on
container exit or `CrashLoopBackOff`/`CreateContainerConfigError`, and reports pull failures (`ImagePullBackOff`,
`InvalidImageName`) as `image_not_found`. It waits for the Pod's `Ready` condition (readiness probe on `/ready`), then
requires `/server_info` through the Service URL. On failure it adds the redacted log tail (session key removed) and
destroys the sandbox, as the Docker driver does. `destroy` is idempotent. It only acts on names matching
`cf-[a-z0-9-]+` and on Pods labelled `codefactory.managed=true`, and it deletes all four objects by name, so it does not
depend on garbage collection. `logs` reads `pods/<name>/log?tailLines=N` (redacted; returns "" while the container
has not started). `list` uses label selectors and reads the exact labels from the `codefactory.labels` annotation.
`relabel()` rewrites the owner, task, expiry and spec labels in one merge patch.

**Error codes.** These are the same as the Docker driver's: `image_not_found`, `sandbox_create_failed`,
`sandbox_not_ready`, `sandbox_destroy_failed`, `sandbox_not_found`, `sandbox_logs_failed`. The Kubernetes analogues of
`docker_unavailable` / `docker_error` are `kubernetes_unavailable` (no config or transport error; retryable for
transport errors) and `kubernetes_error`. New: `network_policy_unsupported` (allowlist requested but no egress proxy
configured; raised before anything is created) and `sandbox_relabel_failed`. HTTP 401/403 messages point to the Role;
429/5xx are `retryable`. API error text goes through `redact_text`.

**Warm pool.** One background task keeps `size` sandboxes from `spec`, each already through `wait_ready`. `create`
hands one over when `spec_matches` holds (image, cpus, memory, pids, network, env) and the pooled sandbox has at least
the requested `ttl_seconds` left. Before handing it over it checks the sandbox again (`wait_ready`, 10 s). A failed
check discards that sandbox and tries the next one, then falls back to `inner.create`. If the provider supports
`relabel`, the labels and expiry are rewritten. Otherwise (Docker) the claim is kept in memory and `list()` reports
the real owner and task. Pooled sandboxes that would expire within `min_remaining_s` (2 h) are replaced. Fill
failures back off up to 60 s and never stop the filler. `close()` / `async with` destroys the sandboxes still in the
pool and leaves handed-over ones alone.

## Decisions (for the lead to record, e.g. as D-17 and D-18)

1. **Plain httpx, no `kubernetes` client library.** It is a small API surface (4 resource types, 6 verbs), it is
   natively async (D-7), and the dependencies stay small. The cost is the kubeconfig parsing in `kubernetes_config.py`
   (the legacy `auth-provider` is not supported; `exec` plugins are).
2. **Policy and key before the Pod; owner references afterwards.** This costs two extra PATCH calls. In return the
   Pod never runs without its NetworkPolicy, and it never hits `CreateContainerConfigError` waiting for its Secret.
   `sandbox-defaults.yaml` adds a default-deny policy as a second layer.
3. **`open` egress excludes private, CGNAT and link-local ranges** (`KubernetesOptions.open_egress_except`). This
   blocks the cloud metadata endpoint and in-cluster services. DNS and the worker's model proxy are allowed
   explicitly. An internal git server in a private range would need this list changed.
4. **The model proxy is reached by Pod IP** (`CF_MODEL_PROXY_URL=http://$(POD_IP):8790`), not through a Service.
   Per-task tokens live in one worker's memory (WS-P), so a load-balanced Service would send requests to a worker that
   does not know the token.
5. **Labels.** Kubernetes label values cannot hold `@`, `:` or `+`, so owner and task ids that are invalid label values
   are replaced by `h-<sha256[:40]>`. Timestamps live only in the annotation. `list(owner=...)` filters on the hash,
   then compares the exact owner from the annotation.
6. **Resources.** The memory request equals the limit (no OOM-eviction surprises). The CPU request is 0.5 × the limit
   (`cpu_request_ratio`), because agents mostly wait on the model. Ephemeral storage is 20 Gi.
   `activeDeadlineSeconds = ttl + 600` is a Kubernetes-side backstop for the reaper. `pids_limit` has no per-Pod field
   in Kubernetes: it needs the kubelet's `podPidsLimit` (see the README).
7. **KEDA scales on all rows of `jobs`** (pending plus leased), not on pending jobs only. Scaling on pending jobs alone
   would scale busy workers down as soon as the queue empties. The brief said "pending jobs": the HPA alternative and
   the commented `metrics-api` trigger use pending jobs, as the brief says.
8. **The warm pool matches env too**, not only image, resources and network. Env cannot change after a container
   starts.
9. **Compose worker uses `network_mode: host`.** The Docker driver returns `http://127.0.0.1:<port>` URLs, so a worker
   in a bridge-network container cannot reach its sandboxes (see Requests R-7).

## Requests

- **R-1 → Lead (composition/worker):** build the provider with `codefactory.sandbox.factory.sandbox_provider_from_settings`
  in `runner/composition.py` and the worker. If the result is a `WarmPoolProvider`, `start()` it when the worker
  starts and `close()` it on shutdown. Please also export `KubernetesSandboxProvider`, `WarmPoolProvider` (and maybe
  `sandbox_provider_from_settings`) from `codefactory.sandbox.__init__`. I left `__init__.py` alone to avoid conflicts
  with WS-P.
- **R-2 → Lead (reaper):** sandboxes owned by `pool` have task ids `pool-<hex>` that are not in the store. The reaper
  must not destroy them as "task gone" while they are unexpired. It should rely on `expires_at` for them.
- **R-3 → WS-S:** please confirm, or tell me the alternatives:
  - `python -m codefactory.api` binds `0.0.0.0:8080` (Dockerfile, compose and manifests assume 8080).
  - `/healthz`, `/readyz` and `/metrics` exist with those paths.
  - The pending-jobs metric is named `codefactory_jobs_pending` (HPA and the commented KEDA trigger use it).
  - The table is `jobs`, and completed jobs are deleted from it (the KEDA query is `SELECT COUNT(*) FROM jobs`).
  - `python -m codefactory.store.migrate` is the migration entry point.
- **R-4 → WS-P (egress proxy):**
  - For compose: the proxy's env names, port (I assumed 3128) and network name (`codefactory-sandboxes`, internal).
  - Does `network.py` start the proxy container itself? If so, the compose `egress-proxy` service should go, or be
    made consistent with it.
  - On Kubernetes, one shared proxy can enforce only the deployment-wide allowlist, not each sandbox's
    `NetworkPolicy.allow`. Per-sandbox lists would need the proxy to map the source Pod IP to the sandbox (e.g. read
    the `codefactory.labels` annotation) or to use per-sandbox proxy credentials.
- **R-5 → Lead (Settings, additive):** `KubernetesSandboxProvider.from_settings(settings, **options)` takes cluster
  options as keyword arguments. Suggested `CF_` fields: `k8s_egress_proxy_url`, `k8s_worker_namespace`,
  `k8s_image_pull_secrets`, `k8s_node_selector`. Until then the worker can pass them.
- **R-6 → Lead (artifacts):** the delivery bundle is pushed after approval, possibly by another worker. With more than
  one worker, the artifacts directory must be shared (the manifests use an RWX PVC) or replaced by an S3
  `ArtifactStore`.
- **R-7 → WS-P / Lead (Docker driver):** add an option to address sandboxes by container IP (or name) on a shared
  network. That would let a containerised worker drop `network_mode: host` in compose.
- **R-8 → Lead (runner):** keep per-task secrets out of `SandboxSpec.env` and keep the runner's sandbox spec equal to
  `factory.pool_spec(settings)` (image, network). Otherwise the warm pool never matches. Profiles whose
  `max_wall_seconds + 1800` exceeds the pool's TTL (4 h) minus idle time also skip the pool.
- **R-9 → Lead (docs):** record the decisions above in `DECISIONS.md`. Update ARCHITECTURE §5 (Kubernetes and warm
  pool implemented) and §8 (KEDA on the jobs table).

## Unverified

- **Everything against a real Kubernetes API server.** There was no cluster on this machine. In particular:
  - schema acceptance of the four objects;
  - Pod Security `restricted` admission of the sandbox Pod;
  - merge-patching `ownerReferences` onto Secrets and NetworkPolicies;
  - garbage collection;
  - the 400 answer of `pods/log` before a container starts;
  - Service DNS reachability from the worker;
  - NetworkPolicy behaviour (whether ipBlock `except` covers pod and service IPs depends on the CNI);
  - in-cluster token rotation;
  - `exec` plugins on EKS, GKE and AKS.

  Run a smoke task on a staging cluster (kind with Calico is enough) before relying on it.
- **The manifests were never applied:** KEDA, the HPA, the RWX PVC, the migrations Job and the egress proxy (its env
  interface is WS-P's).
- **The worker image was not built.** It is large and needs the beats git dependency. The compose stack was not
  started (8 GB Docker limit).
- **The api image** was built once through the Docker lock and checked: UID 10001; imports `codefactory.api`, `store`,
  `fastapi`, `uvicorn`; no `openhands` or `docker`; 304 MB. The image was then removed. `python -m codefactory.api`
  itself does not exist on this branch yet (WS-S).
- **Docker Desktop host networking** (compose worker) was not tested. It is only documented for Linux hosts.

## Open questions

- None blocking. See R-3 and R-4 for the interfaces I assumed.
