# Brief 01 work plan: three parallel sessions

[`01-foundation-and-agent-runner.md`](01-foundation-and-agent-runner.md) is the specification. This file splits it
into three workstreams that can run at the same time in separate coding sessions without editing the same files.

**If you are a session picking this up:** find your workstream below, read the files listed in "Read first", set up
your folder (§2), and work through your milestones in order. Stay inside the paths you own (§3).

## 1. The three workstreams

| | Workstream | Owns | Difficulty |
|---|---|---|---|
| **WS-1** | Foundation and CLI | repo skeleton, tooling, CI, `contracts`, `core`, `cli` | medium, and **first on the critical path** |
| **WS-2** | Sandbox, repo and evals | `sandbox-image/`, `sandbox`, `repo`, `evals/` | medium |
| **WS-3** | Agent and runner | `agent`, `runner`, `profiles/`, end-to-end runs, the model recommendation | **hardest**: SDK internals, threads ↔ asyncio, cancellation, event mapping, integration |

WS-3 is the one the original planning session takes.

## 2. Setup (done once, by the user)

All three sessions share one git repository but work in **separate folders (git worktrees) on separate branches**,
so their files, virtual environments and Docker builds never collide.

```bash
cd /Users/sysone/projects/agent-army/codefactory
git add -A && git commit -m "docs: architecture, decisions, brief 01 and work plan"
git worktree add ../codefactory-ws1 -b ws1-foundation
git worktree add ../codefactory-ws2 -b ws2-sandbox-repo-evals
git worktree add ../codefactory-ws3 -b ws3-agent-runner
```

Open each session in its own folder: `codefactory-ws1`, `codefactory-ws2`, `codefactory-ws3`. Put the local `.env`
(Vizhi settings, §6) in each folder that needs it. It is git-ignored.

## 3. Ownership rules

| Path | Owner | Others may |
|---|---|---|
| root `pyproject.toml`, `Makefile`, `.github/`, `.python-version`, `.gitignore`, `README.md` | WS-1 | request changes (§5) |
| `packages/contracts/` | WS-1 | request changes (§5); never edit |
| `packages/core/` | WS-1 | request changes (§5) |
| `apps/cli/` | WS-1 | — |
| `sandbox-image/`, `packages/sandbox/`, `packages/repo/`, `evals/` | WS-2 | — |
| `packages/agent/`, `packages/runner/`, `profiles/` | WS-3 | — |
| `uv.lock` | everyone | regenerate with `uv lock` after rebasing; never hand-merge it |
| `docs/ARCHITECTURE.md`, `docs/DECISIONS.md` | nobody edits directly | propose changes in your hand-off file (§5) |
| `docs/handoffs/ws-N.md` | each workstream its own file | read |

Each workstream may add dependencies **to its own packages' `pyproject.toml`** and then run `uv lock`.

## 4. Milestones and order

```
WS-1  M1 skeleton ──► M2 contracts+core ────────────────────────────► M6 cli ─────────────┐
                          │                                              ▲                  │
WS-2  M3a image + evals (no Python needed) ─► M3b sandbox ─► M4 repo     │                  ▼
                          │                                              │            M8 eval runs
WS-3  M5a spike (no repo needed) ─────────► M5b agent ─► M5c runner ─────┘──► M7 e2e ─► + recommendation
```

| Milestone | Owner | Contents | Unblocks |
|---|---|---|---|
| **M1** skeleton | WS-1 | Brief §3.1–3.3: uv workspace, empty packages with namespace layout, ruff, pyright, pytest, import-linter contracts, Makefile, CI, beats pin + `sandbox-image/VERSION` (WS-1 creates this one file; WS-2 owns it after) | everyone's Python work |
| **M2** contracts + core | WS-1 | Brief §3.4–3.5 exactly as specified, with tests | WS-2 M3b, WS-3 M5b |
| **M3a** image + evals | WS-2 | Brief §4.1 Dockerfile and build script; brief §5 fixtures, tasks, hidden checks. Needs no Python packages, so starts at once | M7, M8 |
| **M3b** sandbox | WS-2 | Brief §4.2: `SandboxProvider`, `DockerSandboxProvider`, `FakeSandboxProvider`, docker tests | WS-3 M5b, M5c |
| **M4** repo | WS-2 | Brief §4.3: `SandboxFiles` protocol, `LocalRepoSource`, tests | WS-3 M5c |
| **M5a** spike | WS-3 | Starts at once, in a scratch folder (`scratch/`, git-ignored). Prove a native tool call through Vizhi with the candidate models; drive the upstream agent-server image with the SDK against Vizhi on a toy repo; record raw SDK events as samples; find the right LLM routing settings, budget and cancel behaviour, and how stats are reported | M5b |
| **M5b** agent | WS-3 | Brief §4.4–4.5: `AgentEngine`, `AgentSession`, `OpenHandsEngine`, version check, event mapping with recorded samples, `ScriptedAgentEngine`, and `check_tool_calling()` for `cf doctor` | M5c, M6 |
| **M5c** runner | WS-3 | Brief §4.6: `TaskRunner`, sinks, `LocalArtifactStore`, `ProfileStore`, `profiles/*.yaml`, runner tests with fakes | M6, M7 |
| **M6** cli | WS-1 | Brief §4.7: all commands, wired to the runner and to `check_tool_calling()`. Until M5c lands, build against the interfaces with fakes | M7 |
| **M7** end to end | WS-3 | `cf run` succeeds on `node-api`, with Ctrl-C and timeout leaving no containers; fixes across packages are **requested** from their owners, not made directly | M8 |
| **M8** eval runs | WS-3, with WS-2 | `cf eval --repeat 3` for at least two profiles; results committed; recommendation for `MODEL_CODE` in WS-3's hand-off | brief 01 done |

**While waiting for M1/M2:** WS-2 does M3a and WS-3 does M5a; neither needs the workspace. If you need a contract
type before M2 lands, code against the definition in brief §3.5. Never create your own copy inside `contracts/`.

## 5. Working together

- **Commits:** commit freely on your own branch. Rebase on `main` often (`git fetch && git rebase main`, or
  `origin/main` once there is a remote). Never commit to `main` and never push to `main`.
- **Milestone done:** make `make check` pass (and `make test-docker` for Docker work), then push your branch and open
  a pull request to `main` titled `WS-N Mx: <name>`. The user reviews and merges. After a merge, the other sessions
  rebase.
- **Requests between workstreams:** sessions cannot talk to each other. Write the request in **your own** hand-off
  file under "Requests", stating to whom, what and why, then tell the user, who passes it on. Example: "To WS-1: add
  optional field `TaskEvent.source` (str) for raw-event correlation; additive."
- **Hand-off file:** `docs/handoffs/ws-N.md`, kept up to date as you go:
  - Status: milestones done and in progress
  - Decisions made, and any deviations from the brief with the reason
  - Requests to other workstreams
  - Unverified items
  - Open questions for the user
- **Contracts are frozen at M2.** After that, contract changes go through WS-1 by request. Additive changes are
  quick; anything else needs a `DECISIONS.md` entry, proposed by the requester and written by WS-1.
- **Tests stay green on `main`.** Do not merge a red pull request to unblock someone; send them a request with what
  you have instead.

## 6. What the user provides

| Item | Needed by | When |
|---|---|---|
| Candidate coding model names on Vizhi (2–3, with native tool calling) | WS-3 | M5a, day one |
| A dedicated Code Factory Vizhi token with its own budget (D-8), in each worktree's `.env` as `CF_VIZHI_BASE_URL` and `CF_VIZHI_API_KEY` | WS-3, then WS-1 for `cf doctor` | M5a |
| Access to `fillbeats/beats` from this machine (`gh auth setup-git` if it is private) | WS-1 | M1 |
| Docker running | WS-2, WS-3 | M3a, M5a |
| Reviewing and merging pull requests | all | each milestone |

## 7. Kickoff prompts

**WS-1** (folder `codefactory-ws1`):
> Read `AGENTS.md`, `docs/ARCHITECTURE.md`, `docs/DECISIONS.md`, `docs/briefs/01-foundation-and-agent-runner.md` and
> `docs/briefs/01-WORKPLAN.md`. You are WS-1. Do M1, then M2, then M6, staying inside the paths you own. Open a pull
> request at each milestone as the work plan says, and keep `docs/handoffs/ws-1.md` current. M1 is on everyone's
> critical path: finish it first and keep it small.

**WS-2** (folder `codefactory-ws2`):
> Read the same five documents. You are WS-2. Start M3a at once; do M3b after M2 is merged, then M4. Stay inside the
> paths you own, open a pull request at each milestone, and keep `docs/handoffs/ws-2.md` current.

**WS-3** (folder `codefactory-ws3`):
> Read the same five documents. You are WS-3. Start M5a at once in `scratch/`; then M5b and M5c once M2 and M3b are
> merged; then M7 and M8. Stay inside the paths you own, send requests through `docs/handoffs/ws-3.md`, and open a
> pull request at each milestone.
