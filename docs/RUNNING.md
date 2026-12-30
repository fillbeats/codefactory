# Running Code Factory with Superfill

This is the checklist for turning it on: what to create, where each value goes, and how to try it end to end.
Deployment options (Compose, Kubernetes) are in [`deploy/README.md`](../deploy/README.md).

## 1. What runs where

```
Superfill (web + mobile) ──signed POST /tools/<name>──► codefactory API ──► Postgres (tasks, events, jobs, secrets)
        ▲                                                                       ▲
        └── POST /api/internal/github/token ◄── codefactory worker ─────────────┘
                (short-lived GitHub tokens)          │  runs one sandbox per task (Docker or Kubernetes)
                                                     ├─► Vizhi (directly, or through the model proxy)
                                                     └─► GitHub (clone in the sandbox; push and PR from the worker)
```

## 2. Credentials to create (once)

| What | Where to get it | Put it in |
|---|---|---|
| **Dedicated Vizhi token** for Code Factory (never the production key) and 1–3 model names | Vizhi | Code Factory: `CF_VIZHI_BASE_URL`, `CF_VIZHI_API_KEY`; model name in `profiles/default.yaml` (`model:` and its prices) |
| **GitHub App** (Contents, Pull requests, Workflows: read/write; Metadata, Checks, Commit statuses, Deployments: read), installed on a test repository | github.com → Settings → Developer settings → GitHub Apps | Superfill: `GITHUB_APP_ID`, `GITHUB_APP_SLUG`, `GITHUB_APP_CLIENT_ID`, `GITHUB_APP_CLIENT_SECRET`, `GITHUB_APP_PRIVATE_KEY`, `GITHUB_APP_WEBHOOK_SECRET` |
| **Service token** Code Factory uses to ask Superfill for GitHub tokens | `openssl rand -hex 32` | Superfill `INTERNAL_SERVICE_TOKEN` = Code Factory `CF_INTERNAL_SERVICE_TOKEN` |
| **Tool-call signing secret** Superfill uses to sign calls to Code Factory | `openssl rand -hex 32` | Superfill `CODE_FACTORY_SECRET` = Code Factory `CF_SUPERFILL_SECRET` |
| **Vault key** for workspace secrets (optional) | `uv run cf secrets keygen` | Code Factory `CF_VAULT_KEY` |

Never commit these. Code Factory reads `.env` in this repository's root (git-ignored) or the environment; Superfill
reads its `.env.local`.

## 3. Code Factory settings

```bash
# codefactory/.env
CF_VIZHI_BASE_URL=https://<vizhi host>
CF_VIZHI_API_KEY=<dedicated Code Factory token>
CF_DATABASE_URL=postgresql://codefactory:<password>@localhost:5432/codefactory
CF_SUPERFILL_URL=http://localhost:3000            # where the worker reaches Superfill
CF_INTERNAL_SERVICE_TOKEN=<same as Superfill INTERNAL_SERVICE_TOKEN>
CF_SUPERFILL_SECRET=<same as Superfill CODE_FACTORY_SECRET>
# optional
CF_MODEL_PROXY=true                               # sandboxes get a per-task token, not the Vizhi key (D-16)
CF_VAULT_KEY=<from cf secrets keygen>
# Optional: users save their own Vizhi token on the plugin page (docs/SMART_ROUTING.md, D-101).
# CF_USER_TOKENS_KEY / CF_USER_TOKENS_PUBLIC_KEY: both lines from `uv run cf secrets keygen --user-tokens`
# To let Vizhi pick the model: CF_DEFAULT_PROFILE=smart (and "smart" in CF_USER_PROFILES, when that is set).
CF_WORKER_SLOTS=2                                 # tasks per worker; each sandbox reserves ~2 CPU / 4 GB
CF_PER_USER_RUNNING=1
# live apps (D-36): the web app the agent built stays running at a link of its own
CF_LIVE_URL_TEMPLATE=https://{token}.live.example.com/   # default http://{token}.live.localhost:8781/ (this Mac only)
CF_LIVE_IDLE_S=1800                               # stops 30 min after it was last used…
CF_LIVE_MAX_S=10800                               # …and 3 h after it started, whatever
CF_LIVE_PER_USER=2                                # a third one stops the user's oldest
CF_LIVE_ENABLED=true
```

Then set the model in `profiles/default.yaml` (replace `SET-ME-coding-model-on-vizhi`, add
`input_cost_per_mtok`/`output_cost_per_mtok` so the budget limit works) and check the machine:

```bash
uv run cf doctor                   # Docker, image, Vizhi tool calling, profile
uv run cf run --repo ./evals/fixtures/node-api --task "Add GET /health that returns {\"ok\": true}, with a test"
uv run cf eval --profile default   # the benchmark: success rate, time and cost per task
```

## 4. Superfill settings

```bash
# superfill/.env.local (branch code-factory-step4)
CODE_FACTORY_URL=http://localhost:8780            # the Code Factory API (python -m codefactory.api; 8080 in containers)
CODE_FACTORY_SECRET=<same as CF_SUPERFILL_SECRET>
INTERNAL_SERVICE_TOKEN=<same as CF_INTERNAL_SERVICE_TOKEN>
GITHUB_APP_ID=…  GITHUB_APP_SLUG=…  GITHUB_APP_CLIENT_ID=…  GITHUB_APP_CLIENT_SECRET=…
GITHUB_APP_PRIVATE_KEY=…  GITHUB_APP_WEBHOOK_SECRET=…
```

The Code Factory plugin is offered only when `CODE_FACTORY_URL` and `CODE_FACTORY_SECRET` are set. It uses the
user's GitHub connection (connect GitHub first in Plugins).

## 5. Start it (one machine)

```bash
cd codefactory
sandbox-image/build.sh                              # once: the sandbox image
docker run -d --name cf-postgres -e POSTGRES_USER=codefactory -e POSTGRES_PASSWORD=<password> \
  -e POSTGRES_DB=codefactory -p 127.0.0.1:5432:5432 postgres:16-alpine
uv run python -m codefactory.store.migrate          # create the tables
uv run python -m codefactory.api                    # the API on 127.0.0.1:8780
uv run python -m codefactory.worker                 # a worker (another terminal)
uv run python -m codefactory.live --port 8781       # the live gateway: links of live apps (D-36)
uv run python -m codefactory.worker.machines        # the machine gateway on 8782 (D-44), with CF_MACHINE_* below
```

**Machines (D-44), on one computer.** Set `CF_MACHINE_PUBLIC_URL=http://host.docker.internal:8782`,
`CF_MACHINE_DIST_DIR=<repo>/dist/machine` and `CF_MACHINE_IMAGE=codefactory-machine:local`, then build what the
installer serves and the machine image:

```bash
deploy/build_machine_dist.sh dist/machine
docker build -f deploy/machine.Dockerfile --build-arg SANDBOX_IMAGE=codefactory-sandbox:local -t codefactory-machine:local .
docker run -it --rm --add-host=host.docker.internal:host-gateway -v codefactory:/var/lib/codefactory \
  codefactory-machine:local login --server http://host.docker.internal:3000     # approve at localhost:3000/cli/activate
docker run -d --cap-add NET_ADMIN --add-host=host.docker.internal:host-gateway -v codefactory:/var/lib/codefactory \
  codefactory-machine:local up
```

`host.docker.internal` does not resolve on a Mac itself: there, `codefactory` reaches the same gateway with
`CODEFACTORY_GATEWAY=http://127.0.0.1:8782` (`--gateway` on `up` and `run`), which is allowed only for this computer.
Production uses one https address for both (`CF_MACHINE_PUBLIC_URL`, behind TLS).

**Live apps on your domain.** The worker and the gateway must have the same `CF_LIVE_URL_TEMPLATE`. Point a wildcard
DNS record (`*.live.example.com`) at the machine and terminate TLS for it in front of the gateway, for example with
Caddy (`*.live.example.com { tls { dns <provider> … }  reverse_proxy 127.0.0.1:8781 }`; a wildcard certificate needs
the DNS challenge) or a Cloudflare Tunnel with a wildcard public hostname to `http://127.0.0.1:8781`. Each app gets
its own host, never Superfill's: it is agent-written code. Without a domain, links work on this machine only, in
Chrome and Firefox (`*.localhost`).

In Superfill: install **Code Factory** in Plugins, then in a chat: *"@code-factory add a /health endpoint with a
test to acme/web"*. Confirm the card; it shows progress, then *"Ready … Say 'approve' to push"*. Say *approve*; the
card ends with the pull request link. *"cancel it"* stops a task; *"list my code factory tasks"* lists them.

Workspace secrets for checks (for example an npm token):
`printf '%s' "$NPM_TOKEN" | uv run cf secrets set NPM_TOKEN --owner <superfill user id> --repo acme/web`.

## 6. What is verified and what is not

Verified on this machine (macOS, Docker Desktop): every unit test, every Docker test (sandboxes, clone and
delivery through a local git server, the model proxy, the network allow-list, Postgres), and the end-to-end test
`apps/worker/tests/test_end_to_end_docker.py` (signed `create_task` → sandbox run → approval → push → pull request
against a fake GitHub API, then a follow-up on the pull request's branch: a reviewer's commit, a teammate's commit
while waiting for approval, the change replayed on top, the pull request commented on, not duplicated), all with the
scripted model.

Verified with real services (2026-12-20): the Vizhi model `meta/muse-spark-1.2` (`cf doctor`, `cf eval`: 17/18), real
GitHub through Superfill's broker (clone, push, pull request), and Superfill calling the API from chat.

`deploy/k8s` runs on a real cluster (k3s, D-49): `uv run python evals/deployments/k8s.py` starts one in a container,
deploys, uses and attacks it from inside, and removes it.

Not verified yet: follow-ups (D-18) against real GitHub and a real model (the Vizhi token's quota is used up), Linux
CI, and a managed Kubernetes with several nodes, a ReadWriteMany volume and gVisor or Kata.
