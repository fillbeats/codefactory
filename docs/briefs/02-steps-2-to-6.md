# Brief 02: steps 2 to 6 (GitHub delivery, API and queue, Superfill integration, safety, scale)

Read first: `AGENTS.md`, `docs/ARCHITECTURE.md`, `docs/DECISIONS.md` (D-12 to D-16 are new), and the handoffs in
`docs/handoffs/`. Brief 01 still describes everything that exists. This brief adds what turns `cf run` into the
product: a task from Superfill chat becomes a pull request.

## 1. The finished flow

```
Superfill chat ──"@code-factory add dark mode to acme/web"──► model calls code_factory__create_task (user confirms)
  │  POST {CODE_FACTORY_URL}/tools/create_task   (HMAC-signed, user id inside)          contracts.tools
  ▼
apps/api ── validates, stores TaskRecord(queued) + run job ──► returns a task card (queued)
  ▼
apps/worker ── claims the run job (lease) ─► TaskRunner:
     sandbox ─► GitHubRepoSource clones acme/web (token from Superfill's broker) ─► agent ─► diff ─►
     commit on codefactory/<slug>-<id> inside the sandbox ─► git bundle kept as an artifact ─► checks
  ─► TaskRecord: awaiting_approval (or straight to pushing when approval is off)
Superfill card refresh (get_task) shows "Waiting for your approval"; the user says "approve" ─► approve_task
  ─► deliver job ─► worker pushes the bundle with a fresh push token and opens the PR ─► succeeded + PR link
```

## 2. Decisions (recorded in DECISIONS.md)

- **D-13 Queue: Postgres.** `jobs` table claimed with `FOR UPDATE SKIP LOCKED` and leases (resolves D-11). No extra
  infrastructure; fair per-user limits are one SQL condition. Redis pub/sub can come later for live events.
- **D-14 API: FastAPI on uvicorn.** Async, Pydantic v2 native, OpenAPI for free. The API never imports the runner,
  agent, sandbox or repo (import-linter contract).
- **D-15 Delivery through a bundle.** The runner commits inside the sandbox and saves `git bundle base..branch` as an
  artifact; the sandbox is destroyed. Pushing (after approval, possibly hours later) needs no sandbox: the worker
  makes a temporary bare repository on its own host, fetches `base_sha` from GitHub, fetches the bundle, and pushes
  the branch. No checkout happens on the host, so repository hooks and filters never run there.
- **D-16 Tokens never stay in the sandbox.** Clone: the token is uploaded to a 0600 file read by a `GIT_ASKPASS`
  script, used once, deleted before the agent starts, and the remote URL holds no credentials. Models: from step 5
  the sandbox gets a per-task token for Code Factory's model proxy instead of the Vizhi key (closes D-8).

## 3. Workstreams

Each workstream has its own branch and folder (a git worktree of this repository, created by the lead), and owns
the paths listed. Touch nothing else; if you need a change elsewhere, write it under "Requests" in your handoff
(`docs/handoffs/<ws>.md`). Shared interfaces already exist on the base branch and must not change shape without
the lead: `codefactory.contracts` (1.3.0 incl. `contracts.tools`), `codefactory.store.base.TaskStore`,
`codefactory.repo.base.GitTokenProvider`, `Settings` fields in `codefactory.core.settings`.

| WS | Folder / branch | Owns |
|---|---|---|
| **G** git service (step 2) | `cf-g` / `ws-g-github` | `packages/repo/**`, `packages/agent/src/codefactory/agent/types.py` + `openhands_engine.py` + `testing.py` (only to add `download`), `packages/runner/**` (delivery stage only) |
| **S** store and API (step 3) | `cf-s` / `ws-s-api` | `packages/store/**`, `apps/api/**` |
| **P** safety (step 5) | `cf-p` / `ws-p-safety` | `packages/modelproxy/**`, `packages/agent/src/codefactory/agent/llm.py`, `packages/sandbox/src/codefactory/sandbox/network.py` (+ the network part of `docker_provider.py`), `sandbox-image/egress-proxy/**` |
| **K** scale (step 6) | `cf-k` / `ws-k-scale` | `packages/sandbox/src/codefactory/sandbox/kubernetes.py`, `.../warm_pool.py`, `deploy/**` |
| **U** Superfill (step 4) | Superfill worktree `superfill-cf` / `code-factory-step4` (+ mobile `superfill-mobile-cf`) | the `code-factory` plugin manifest, task-card refresh, web and mobile polling |
| **Lead** | `codefactory` / integration | `apps/worker/**`, vault, reaper loop, CLI additions, merges, docs |

### WS-G: GitHub source and delivery (step 2)

1. `SuperfillBroker(GitTokenProvider)` in `repo/broker.py`: `POST {superfill_url}/api/internal/github/token` with
   `Authorization: Bearer <internal_service_token>` and `{userId, connectionId, repository, access}`; response
   `{token, expiresAt, installationId}`. Map 401/403/404/409/5xx and transport errors to the `RepoError` codes in the
   protocol's docstring (5xx and transport: `broker_unavailable`, retryable). httpx, timeout 15 s, never log the token.
2. `GitHubRepoSource(RepoSource)` in `repo/github.py`: pull token → upload askpass script + 0600 token file under
   `/tmp/cf-git-<id>/` → `git clone --depth 50 --branch <base or default> {github_git_url}/<repo>.git <workdir>` with
   `GIT_ASKPASS`, `GIT_TERMINAL_PROMPT=0` → delete the files (also on failure) → baseline = `HEAD` (no extra commit),
   `had_git=True`. Resolve the default branch from the clone (`git symbolic-ref --short HEAD`). Repo factory:
   `RepoSources(broker)` callable replacing `repo_source_for` in composition (keep `repo_source_for` for local).
3. Delivery helpers in `repo/delivery.py`:
   - `commit_change(target, *, workdir, branch, message) -> str` (commit sha): `git switch -c <branch>`, commit the
     already-staged index with a fixed author (`Code Factory <codefactory@users.noreply.github.com>`),
     `--no-verify`, `core.hooksPath=/dev/null`, `commit.gpgsign=false`. Never includes `.cf-hidden/`.
   - `bundle_change(target, *, workdir, base_sha, branch) -> bytes`: `git bundle create` into `/tmp`, download, delete.
     Needs `SandboxFiles.download(path) -> bytes`: add it to `SandboxFiles`, `AgentWorkspace`,
     `RemoteAgentWorkspace` (SDK `file_download`), `LocalAgentWorkspace` and the repo test fakes.
   - `push_bundle(bundle: Path, *, repository, base_sha, branch, token, git_url) -> None` on the host: temp bare repo,
     `git fetch` the base sha (depth 1) with the token in an `http.extraHeader` passed via `GIT_CONFIG_*` env (not
     argv), `git fetch <bundle> <branch>:<branch>`, `git push origin <branch>` (no force: refuse to overwrite a
     branch that exists with other commits → `RepoError("branch_exists")`). Temp dir always removed.
   - `GitHubApi` in `repo/github_api.py`: `create_pull_request(token, repository, head, base, title, body, draft)`
     → `(number, html_url)`; 422 "already exists" → find and return the open PR for `head`.
4. Runner: when `spec.delivery.mode != "none"` and the run succeeded (checks passed if `require_checks_pass`),
   commit right after `collect_diff` (the index holds exactly the agent's change), bundle it to artifact
   `delivery.bundle`, and put a `DeliveryResult(pushed=False)` on `RunResult.delivery`. Branch default:
   `codefactory/<slug of prompt, 30 chars>-<task id first 8>`. Emit a `status` event `{"stage": "committing"}`.
   No diff → no delivery (the run's existing `no_changes` outcome). Add `TaskRunner.run(..., first_seq=1)` so the
   worker can continue event numbering after a retry.
5. Tests: unit tests with fakes for every helper; a docker test that clones from a **local git daemon** reachable as
   `git://host.docker.internal:<port>/` (set `github_git_url`), runs the scripted model, commits, bundles, and
   `push_bundle`s into a local bare repository (path remote), then checks the branch and commit there.

### WS-S: store and API (step 3, plus the tool surface for step 4)

1. `MemoryTaskStore` and `PostgresTaskStore` implementing `TaskStore` exactly as its docstring says. SQLAlchemy 2.0
   Core (async, asyncpg), Alembic migrations in `packages/store/src/codefactory/store/migrations/` (runnable as
   `uv run python -m codefactory.store.migrate`). Tables: `tasks` (record columns + `spec`/`result`/`delivery`/
   `error` as JSONB, `chat_id`, `call_id`, unique `(owner, call_id)`), `task_events` (pk `(task_id, seq)`), `jobs`,
   `workspace_secrets` (pk `(owner, repository, name)`, `ciphertext bytea`). One shared test suite runs against both
   stores (memory always; Postgres under `-m docker` using a throwaway `postgres:16-alpine` container).
2. `apps/api` (FastAPI): `create_app(settings, store) -> FastAPI` and `python -m codefactory.api` (uvicorn).
   - `POST /tools/{tool_name}`: verify the HMAC exactly as `contracts.tools` says (constant-time, 300 s window, raw
     body), parse `ToolRequest`, validate `input` with `TOOL_INPUTS[tool_name]`, dispatch. Always HTTP 200 with
     `ToolSuccess`/`ToolFailure` for tool-level outcomes; 401 for bad signatures; 404 unknown tool.
     - `create_task`: needs `connectionId` (else `ToolFailure("github_not_connected")`); builds
       `TaskSpec(repo=GitHubRepoSource(...), delivery=Delivery(mode=deliver, require_approval=...), checks=...,
       profile="default")`, title from the task text (≤ 80 chars), `call_id` idempotency → `TaskCard(queued)`.
     - `get_task`, `list_tasks`, `approve_task`, `cancel_task`: only the caller's own tasks (another user's task
       id answers `task_not_found`). Cards: status mapping queued→queued; provisioning…checking, pushing→running;
       awaiting_approval→running with detail "Ready: N files changed, checks passed. Say 'approve' to push.";
       succeeded→succeeded (url = PR or branch URL, https only); failed/cancelled/timed_out/budget_exceeded→failed
       with the error message. `summary` is one or two sentences for the model.
   - `GET /v1/tasks/{id}`, `GET /v1/tasks/{id}/events?after=N` (JSON), `GET /v1/tasks/{id}/stream` (SSE, resumable
     with `Last-Event-ID`, polls the store), signed with the same HMAC over `"<timestamp>.<method> <path>"` and the
     user id in `X-Superfill-User`. `GET /healthz` (no auth), `GET /readyz` (store reachable), `GET /metrics`
     (Prometheus text: pending jobs, tasks by status).
3. Tests: signature (good, stale, tampered body, wrong secret), every tool with the memory store, ownership
   isolation, idempotent create, SSE resume. No Docker needed except the Postgres suite.

### WS-P: safety (step 5)

1. Model proxy (`codefactory.modelproxy`): a Starlette app that forwards OpenAI-compatible `POST /v1/chat/completions`
   (streaming and not) and `GET /v1/models` to Vizhi with the real key. Callers authenticate with a per-task token
   (`ModelGrants.grant(task_id, owner, model, budget_usd) -> Grant(base_url, api_key)`, `revoke(task_id)`), random
   32 bytes, held in memory (worker process). Enforces: model must equal the granted model, per-task USD budget
   (from usage × the profile's prices), request size cap, `X-Vizhi-Tags` added (task, owner). Redacts nothing it
   does not need to see; never logs bodies or keys. Revoked or unknown token → 401.
2. Agent side (`llm.py`): `build_llm(...)` accepts an optional endpoint override `(base_url, api_key)`; the runner
   passes it when a `ModelAccess` port is configured (add the port in `runner/ports.py` and an optional
   `model_access` argument on `TaskRunner`; coordinate the `runner.py` lines with WS-G via the lead).
3. Network allow-list for Docker (`sandbox/network.py`): an internal network `codefactory-sandboxes` (no route out)
   plus an egress proxy container (`sandbox-image/egress-proxy/`, a small CONNECT/HTTP proxy that allows only
   `NetworkPolicy.allow` hosts and the model proxy) attached to both that network and the default bridge. Sandboxes
   in allowlist mode join only the internal network and get `HTTP(S)_PROXY`. Document the deployment constraint:
   the worker must then reach sandboxes over the internal network (run the worker in a container on it), so
   `open` stays the default for local development.
4. Tests: proxy unit tests with a fake upstream (httpx MockTransport), budget enforcement, token revocation,
   streaming pass-through; network unit tests with the fake Docker client; a docker test that shows a restricted
   sandbox cannot reach a non-allowed host but can reach an allowed one through the proxy.

### WS-K: scale (step 6)

1. `KubernetesSandboxProvider(SandboxProvider)` in `sandbox/kubernetes.py` with plain httpx against the Kubernetes
   API (in-cluster service account or kubeconfig): a Pod (agent-server image, non-root, `runAsNonRoot`,
   `allowPrivilegeEscalation: false`, capabilities drop ALL, seccomp RuntimeDefault, resources from `SandboxSpec`,
   optional `runtimeClassName`, labels as in Docker, `SESSION_API_KEY` from a per-sandbox Secret), a ClusterIP
   Service, a NetworkPolicy per `NetworkPolicy` (allowlist → egress only to the egress proxy / DNS), owner
   references so deleting the Pod cleans up. `wait_ready`, `list`, `destroy` (idempotent), `logs`. Tests against a
   fake API server (httpx MockTransport). Mark it unverified on a real cluster in the handoff.
2. `WarmPoolProvider(inner, size)` in `sandbox/warm_pool.py`: keeps `size` ready sandboxes created with a generic
   spec; `create` hands one over when the spec matches (image, resources, network) and refills in the background,
   else delegates. Pooled sandboxes carry an owner label of `pool` until claimed (labels updated where the provider
   supports it; otherwise tracked in memory and destroyed on shutdown).
3. `deploy/`: Dockerfiles for `api` and `worker` (uv, non-root), `docker-compose.yml` (postgres, api, worker with the
   Docker socket, egress proxy), Kubernetes manifests (`deploy/k8s/`: namespaces, api Deployment + Service, worker
   Deployment + ServiceAccount + Role for pods/services/secrets/networkpolicies in the sandbox namespace, migrations
   Job, KEDA `ScaledObject` on the pending-jobs metric, plus an HPA alternative), and `deploy/README.md`.
4. Tests: provider unit tests; warm pool tests with `FakeSandboxProvider`; `docker compose config` validates.

### WS-U: Superfill integration (step 4)

In a Superfill worktree on a new branch from `code-factory-plugin`. **Do not touch the uncommitted changes in the
main Superfill folder.** Keep edits to existing files minimal (registration lines only); put new code in new files.
1. `src/lib/plugins/code-factory.manifest.ts`: plugin `code-factory`, auth through the GitHub connection, `remote:
   { urlEnv: "CODE_FACTORY_URL", secretEnv: "CODE_FACTORY_SECRET" }`, tools exactly as `contracts.tools`
   (`create_task` write + confirm + longRunning; `get_task`, `list_tasks` read; `approve_task`, `cancel_task` write +
   confirm), Zod input schemas mirroring the Pydantic ones. Register it in the catalog.
2. Task-card refresh: `POST /api/tools/calls/{id}/refresh` (session auth, same-origin): for a stored call of plugin
   `code-factory` whose card is a non-terminal `task` card, call the remote `get_task` with the stored task id,
   update the stored card (and the message's `meta.tools` copy), return it. Rate-limited per user.
3. Web and mobile: while a task card is `queued`/`running`, refresh it every 5 s while visible (stop when terminal,
   hidden, or after 2 h); show the detail text.
4. Tests (node:test): manifest validation, refresh route (ownership, terminal no-op, remote errors), polling helper.

## 4. Done means

- `make check` passes (lint, pyright strict, import-linter, unit tests) on your branch, and your docker tests pass
  when run through `uv run python scripts/docker_lock.py ...` (one Docker test run at a time on this machine:
  Docker has 8 GB and each sandbox reserves 4 GB).
- Your handoff `docs/handoffs/<ws>.md` lists what is where, decisions, requests, and what is unverified.
- Commit on your branch only. Never push. Never commit to `main`. No secrets in code, logs, tests or commits.
