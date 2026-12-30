# Code Factory: Architecture

Code Factory turns a coding request ("add dark mode to the settings page") into a finished, reviewed change in the
user's GitHub repository. It runs a coding agent in an isolated sandbox, checks the result, waits for the user's
approval, and pushes. Users reach it through Superfill (web and mobile) as a plugin. They never call Code Factory
directly.

This document describes the whole system. It is the reference when a design question comes up. Decisions and the
reasons behind them are in [`DECISIONS.md`](DECISIONS.md). Each build step has its own brief in [`briefs/`](briefs/).

## 1. System context

```
 Superfill web / mobile
        │ (session cookie + MFA)
        ▼
 Superfill  ── plugin registry, connector broker (GitHub tokens), tool router, GitHub webhook
        │ signed service requests (HMAC, user id inside)            ▲ task events, status
        ▼                                                           │
 Code Factory ───────────────────────────────────────────────────────┘
        │ creates and drives sandboxes
        ▼
 Sandbox (one per task): beats agent-server + repo checkout + toolchains
        ├─► Vizhi (models)
        └─► GitHub (short-lived, one-repo token)
```

Neighbouring systems and what Code Factory needs from them:

| System | Role | Code Factory uses |
|---|---|---|
| Superfill | The product users see | Signed requests in; the broker's `POST /api/internal/github/token` for GitHub tokens; displays events |
| beats (`fillbeats/beats`) | Fork of the OpenHands Software Agent SDK | The agent: `openhands-sdk` and `openhands-tools` in Python, and the agent-server container image |
| Vizhi | Model gateway | OpenAI-compatible chat completions with native tool calling |
| GitHub | Code hosting | Clone, push, PRs, through a GitHub App installation token |

## 2. Components

Grouped by where they run. Numbers match the overview discussed with the team.

### Front: `apps/api` (from step 3)

| # | Component | Responsibility |
|---|---|---|
| 1 | Gateway | Verify Superfill's request signature and timestamp; extract the user id. Nothing else authenticates users. |
| 2 | Workspace API | A workspace is a user's repo, default branch, push policy and linked Superfill project. |
| 3 | Task API | Create, read, approve, cancel tasks. Creation only stores and enqueues; it never runs work. |
| 4 | Event stream | Live task events to Superfill, resumable from a sequence number. |

### Middle

| # | Component | Responsibility |
|---|---|---|
| 5 | Queue and scheduler | Fair start order across users; per-workspace, per-user and global concurrency limits. Behind a `TaskQueue` interface; the implementation is chosen in step 3. |

### Back: `apps/worker` (from step 2)

| # | Component | Responsibility | Package |
|---|---|---|---|
| 6 | Orchestrator | Drives one task through its states (§4). The core of Code Factory. | `codefactory.runner` |
| 7 | Sandbox manager | Create, health-check, list, destroy sandboxes. Resource limits, network policy, labels for cleanup. | `codefactory.sandbox` |
| 8 | Git service | Clone with a broker token (or continue on an existing branch), commit, push on top of what GitHub has (fast-forward, or replay onto a branch that moved; never force), open or update the PR (D-15, D-18). | `codefactory.repo` |
| 9 | Checks runner | Run build, lint and test commands in the sandbox and record results. | `codefactory.runner` |
| 10 | Event collector | Turn agent events into Code Factory `TaskEvent`s, store them, publish them. | `codefactory.agent` (normalizing) + `codefactory.runner` (sinks) |

### Sandbox

| # | Component | Responsibility |
|---|---|---|
| 11 | Sandbox image | beats agent-server image plus the toolchains the agent needs. One container per task. `sandbox-image/` |
| 12 | Model access | How the agent reaches Vizhi. Step 1: a dedicated Vizhi token passed in the agent spec. Step 5: a per-task proxy or token, so the main key never enters a sandbox. |

### Supporting

| # | Component | Responsibility |
|---|---|---|
| 13 | Secrets vault | Per-workspace environment values for checks, injected at run time, never committed (step 5). |
| 14 | Reaper | Destroy sandboxes past their TTL or whose task is gone; found by container labels. |
| 15 | Artifact store | Full logs, raw agent events, diffs, results. Local directory first; S3-compatible later. `ArtifactStore` interface. |

### Infrastructure

Postgres (from step 3), Redis (from step 3), Docker (step 1) then Kubernetes (step 6), a container registry for
the sandbox image, S3-compatible storage (later).

## 3. Code structure

A `uv` workspace monorepo in Python. Every component is a package under one namespace, `codefactory.*`, in the same
way beats uses `openhands.*`.

```
codefactory/
├── pyproject.toml          workspace root: members, ruff, pyright, pytest, import-linter
├── packages/
│   ├── contracts/          codefactory.contracts  Pydantic models shared by everything (and exported as JSON Schema)
│   ├── core/               codefactory.core       settings, logging, errors, ids, clock
│   ├── sandbox/            codefactory.sandbox    SandboxProvider protocol + drivers (docker; kubernetes later)
│   ├── repo/               codefactory.repo       RepoSource protocol + sources (local; github in step 2)
│   ├── agent/              codefactory.agent      the only adapter to OpenHands: profile → agent, session, event mapping
│   └── runner/             codefactory.runner     TaskRunner: composes sandbox + repo + agent + checks + artifacts
├── apps/
│   ├── cli/                codefactory.cli        the `cf` command
│   ├── worker/             (step 2–3)
│   └── api/                (step 3)
├── profiles/               agent profiles (YAML): model, tools, limits
├── sandbox-image/          Dockerfile and build script for the sandbox image
├── evals/                  benchmark tasks, fixture repos, results
└── docs/                   this file, DECISIONS.md, briefs/
```

### Dependency rules

These are enforced by import-linter in CI.

```
apps (cli, worker, api)
   └─► runner
         ├─► agent    ─► openhands-sdk, openhands-tools   (only package allowed to import openhands)
         ├─► sandbox  ─► docker                           (only package allowed to import docker)
         └─► repo
               all of the above ─► core ─► contracts
```

- `agent`, `sandbox` and `repo` never import each other. They meet only in `runner`, through the interfaces in
  `contracts` and their own protocols.
- `contracts` depends on Pydantic only. It is the shape of the system and changes deliberately (§6).
- `apps/api` (step 3) depends on `contracts`, `core` and the database layer. It must not pull in OpenHands or
  Docker, so it stays small and fast to deploy.

## 4. Task lifecycle

The full state machine. Step 1 implements the part from `provisioning` to `finished`, with no queue, approval or
push.

```
queued ─► provisioning ─► preparing_repo ─► running_agent ─► checking ─► awaiting_approval ─► pushing ─► succeeded
   │            │                │                │              │               │                │
   └────────────┴────────────────┴────────────────┴──────────────┴───────────────┴────────────────┴─► failed
                                                                                                    ├─► cancelled
                                                                                                    └─► timed_out / budget_exceeded
```

- Every transition writes a `TaskEvent` of kind `status`.
- Terminal states always release the sandbox: destroy it, or park it for a follow-up (step 5+).
- Only the orchestrator changes state. The agent never commits or pushes; it leaves changes in the working tree, and
  the orchestrator diffs, checks, commits and pushes.
- Follow-ups (D-18): a task given an existing branch (a pull request's) starts from it and its change goes on top;
  the open pull request is updated, not duplicated. GitHub events (CI, reviews, comments) reach the user through
  Superfill, which notifies and discusses them; Code Factory only receives the resulting task.

## 5. Extension points

Each of these is an interface defined now, with one implementation at first. Swapping or adding an implementation
does not touch the rest of the system.

| Interface | Package | Now | Later |
|---|---|---|---|
| `SandboxProvider` | sandbox | Docker on one host | Kubernetes (gVisor/Kata), a remote sandbox API, warm pools |
| `RepoSource` | repo | Local directory, copied in | GitHub clone with broker token; create new repo |
| `AgentProfile` (data) | contracts + `profiles/` | One default profile on Vizhi | Per-workspace profiles, other models, sub-agents, skills |
| `AgentSession` | agent | OpenHands `RemoteConversation` | Another engine, if ever needed, behind the same session |
| `EventSink` | runner | Console + JSONL file | Postgres + Redis pub/sub |
| `ArtifactStore` | runner | Local directory | S3-compatible |
| `TaskQueue` | (step 3) | — | Chosen in step 3 |
| `ModelAccess` | agent | Static Vizhi token from settings | Per-task token or proxy (step 5) |

## 6. Contracts

`codefactory.contracts` holds the models every part agrees on. Main ones:

- `TaskSpec`: what to do. Prompt, repo source, profile name, limits, check commands.
- `AgentProfile`: how the agent is configured. Model, tools, limits, prompt additions.
- `SandboxSpec` and `SandboxHandle`: what sandbox to create, and how to reach it.
- `TaskEvent`: one thing that happened, in Code Factory's own vocabulary. OpenHands event types never leave
  `codefactory.agent`.
- `RunResult`: the outcome. Status, diff and stats, check results, metrics (time, tokens, cost).

Rules:

- Additive changes (a new optional field, a new event kind) are fine. Renaming or removing a field, or changing its
  meaning, needs an entry in `DECISIONS.md` and a version bump of the contract.
- `TaskEvent` has a `kind` field. Consumers must ignore kinds they do not know.
- From step 4, the models are exported as JSON Schema (`cf contracts export`), and Superfill generates its
  TypeScript types from that file. Superfill and Code Factory therefore cannot drift silently.

## 7. Security model

Each hop has its own narrow, short-lived credential:

| Hop | Credential | Step |
|---|---|---|
| User → Superfill | Session cookie + MFA (exists) | — |
| Superfill → Code Factory | HMAC-signed request with timestamp and user id; private network only | 4 |
| Code Factory → Superfill broker | `INTERNAL_SERVICE_TOKEN` | 2 |
| Code Factory → sandbox | Random session key per sandbox (`SESSION_API_KEY`) | 1 |
| Sandbox → GitHub | 1-hour installation token for one repository | 2 |
| Sandbox → Vizhi | Dedicated Code Factory Vizhi token with its own budget (step 1); per-task token or proxy (step 5) | 1 / 5 |
| User → their machine (`codefactory login`) | Device login in Superfill (second factor or a fresh sign-in); the machine keeps an Ed25519 key, Code Factory its public half | D-44 |
| Machine → machine gateway | TLS WebSocket; the key signs a one-time challenge bound to the gateway's address; revocation cuts it off | D-44 |
| Machine → GitHub, model | Per task, from the gateway: a read-only token for that task's repository, a model-proxy token for its budget | D-44 |

Sandbox rules from step 1: runs as the image's non-root user; no host directory mounts (the repo is copied in);
CPU, memory and process limits; the agent server's port is published on `127.0.0.1` only; labels identify owner,
task and expiry so the reaper can find it.

Since D-45 a Docker sandbox reaches the internet but no private address (its host, the host's network, a cloud's
metadata service) except its model endpoint.

Planned for step 5: outbound network allow-list (GitHub, package registries, model access only), secret redaction
on all stored events, and treating repository content as untrusted input (prompt injection).

## 8. Scale model

- The API is stateless; run copies behind a load balancer.
- Task creation only stores and enqueues, so it stays fast under load. Work starts when capacity allows.
- Workers mostly wait on agents, so one worker supervises many tasks. Add workers when the queue grows.
- **Sandboxes are the cost.** Each running task is a container (about 2 vCPU and 4 GB, to be measured in step 1).
  Concurrency is capped globally and per user. Move from one Docker host to Kubernetes when queue waits get long.
- Live events go through Redis pub/sub to whichever API copy holds the client's stream; Postgres keeps them for
  replay.
- The model gateway is likely the real limit. Every model call is tagged with task and user for cost tracking, and
  the scheduler slows down when Vizhi returns 429s.

## 9. Roadmap

| Step | Builds | Proves | Status (2026-12-20) |
|---|---|---|---|
| 0 | Repo foundation: workspace, tooling, CI, contracts, core | Agents can work in the repo safely | Done |
| 1 | Agent runner: sandbox image, Docker driver, agent adapter, task runner, `cf run`, `cf eval` | The beats agent on a Vizhi model can finish real coding tasks; cost and time per task | Built; real-model evals wait for a Vizhi token |
| 2 | Git service and worker skeleton: clone from GitHub with a broker token, branch, commit, push | Task → branch on a real repo | Built (brief 02, WS-G); tested against a local git server |
| 3 | API, queue, Postgres, events | Tasks over HTTP, queued, watchable | Built (WS-S, lead: worker) |
| 4 | Superfill integration: signed requests, `code_factory__*` tools, task cards | Usable from chat on web and mobile | Built (WS-U, Superfill branch `code-factory-step4`) |
| 5 | Safety: checks gate, approval, secrets vault, reaper, network allow-list, model access proxy | Ready for real users | Built (WS-P, lead) |
| 6 | Scale: Kubernetes provider, warm pool, autoscaling | Many users at once | Built (WS-K); not run on a real cluster |

How to run all of it: [`RUNNING.md`](RUNNING.md). What is verified and what is not: its §6.
