# Code Factory

Code Factory turns a coding request into a finished, reviewed change in a GitHub repository. It runs the beats
(OpenHands) coding agent in an isolated sandbox, checks the result, and pushes after the user approves. It is offered
to users as a plugin in Superfill, on web and mobile.

**Licence:** source available, [PolyForm Noncommercial 1.0.0](LICENSE.md). You may read, clone, run and change it for any
noncommercial purpose. Commercial use needs our permission. See [Licence and contributing](#licence-and-contributing).

**Status:** works from start to end on one computer, not live yet. What is completed, what is needed and what is open:
[`docs/STATUS.md`](docs/STATUS.md).

| Document | What it covers |
|---|---|
| [`docs/STATUS.md`](docs/STATUS.md) | What works, what is needed before it goes live, what is open |
| [`docs/MACHINES.md`](docs/MACHINES.md) | Running tasks on your own computer: install, login, modes, security |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | System context, components, code structure, task lifecycle, security, scale, roadmap |
| [`docs/DECISIONS.md`](docs/DECISIONS.md) | Decisions and their reasons |
| [`docs/briefs/`](docs/briefs/) | One build brief per step, and the work plan for parallel sessions |
| [`docs/handoffs/`](docs/handoffs/) | Status, decisions and requests from each workstream |
| [`AGENTS.md`](AGENTS.md) | Rules for coding agents working in this repository |

Turning on the whole product (API, worker, Superfill, GitHub App, Vizhi): [`docs/RUNNING.md`](docs/RUNNING.md).

Without Vizhi, Claude can be the model through the Agent Client Protocol: start `scripts/acp_bridge.sh` and use
`--profile claude-acp` (see D-19 in DECISIONS.md and `packages/acpmodel`). Without a Claude account, OpenCode's free
models work the same way: `CF_ACP_AGENT="opencode acp" scripts/acp_bridge.sh --port 8792` and `--profile
opencode-acp` (D-23; OpenCode is started locked down, and free models have a usage limit: the bridge answers 429
with `Retry-After`, and `cf doctor` says how long to wait, D-30).
Codex CLI (your ChatGPT plan) and Antigravity CLI (your Google account) work the same way, each on its own bridge:
`CF_ACP_AGENT=<path>/codex-acp scripts/acp_bridge.sh --port 8793` with `--profile codex-acp`, and
`CF_ACP_AGENT="$HOME/.gemini/bin/agy acp" scripts/acp_bridge.sh --port 8794` with `--profile antigravity-acp` (D-40).
Codex can also be the whole agent, with its own tools, inside the sandbox: `--profile codex-native` with
`CF_NATIVE_LOGINS=true`. It signs in with this machine's Codex login (`codex login`), copied into the sandbox for the
run without its refresh token and removed when the run ends; no bridge needed (D-42).
Deployment: [`deploy/README.md`](deploy/README.md).

## Setup

You need:

- [`uv`](https://docs.astral.sh/uv/) 0.9 or newer. It installs Python 3.12 for you (`.python-version`).
- Docker, running, for sandboxes and `make test-docker`.
- Access to [`fillbeats/beats`](https://github.com/fillbeats/beats). The repository is public, so `uv sync` fetches
  it over HTTPS without credentials. If it is ever made private, run `gh auth setup-git` (or configure another git
  credential helper for `github.com`) before `uv sync`, and give CI a read token. The code is never vendored.
- A `.env` file in the repository root for model access (git-ignored, never committed):

  ```bash
  CF_VIZHI_BASE_URL=https://api.vizhiops.gtools.in
  CF_VIZHI_API_KEY=...   # a dedicated Code Factory token with its own budget (D-8), never Superfill's
  ```

Then:

```bash
uv sync        # creates .venv with every package, the beats SDK and the dev tools
make check     # should pass on a fresh checkout
```

## Commands

| Command | Does |
|---|---|
| `make sync` | `uv sync`: install everything |
| `make lint` | `ruff check` and `ruff format --check` |
| `make format` | Apply formatting and safe lint fixes |
| `make typecheck` | `pyright` in strict mode |
| `make arch` | `lint-imports`: the dependency rules in ARCHITECTURE.md §3 |
| `make test` | Unit tests. No Docker, no model |
| `make test-docker` | Tests marked `docker` |
| `make check` | lint, typecheck, arch and unit tests. Must pass before a hand-off or pull request |

Tests marked `llm` need a real model and run only by hand: `uv run pytest -m llm`.

## The `cf` command

```bash
uv run cf doctor                       # is this machine ready? one line per check, with a fix hint
uv run cf profiles                     # agent profiles: model, prices, limits
uv run cf run --repo ./evals/fixtures/node-api --task "Add GET /health that returns {\"ok\": true}, with a test"
uv run cf eval --profile default --repeat 3
uv run cf sandbox ls                   # Code Factory containers (found by label)
uv run cf sandbox rm --expired         # or: rm ID…, rm --all
```

Run `cf` from this repository's root (where `.env` and `profiles/` are), and point `--repo` at the repository to work
on. `cf run` refuses to start if its `.env` or `profiles/` would come from inside `--repo`, so a repository can never
configure where your API key goes (D-12). `.env` files are never copied into the sandbox.

| Command | Notes |
|---|---|
| `cf run --repo PATH --task TEXT` | Also `--task-file F`, `--profile NAME`, `--check CMD` (repeatable), `--max-minutes N`, `--max-usd X`, `--keep-sandbox` (debug), `--json` (print only the `RunResult`). Exit 0 succeeded, 1 failed, 2 configuration error, 130 Ctrl-C. Artifacts go to `.cf/runs/<task-id>/`. |
| Ctrl-C during `run` or `eval` | First press: stop the agent and clean up. Second press: exit now, still removing the task's sandbox. Third press: exit immediately; check `cf sandbox ls`. |
| `cf eval` | `--profile NAME`, `--only ID` (repeatable), `--parallel N`, `--repeat K`, `--evals-dir`. Writes `evals/results/<date>-<profile>.md` (never overwrites). An `expect: explanation` task succeeds when the agent finishes without changes and the checks pass. |
| `cf doctor` | Docker, sandbox image, image version = SDK version, profile (placeholder model, budget without prices), Vizhi reachable with the key, the model answers, a native tool call round-trips. Exit 1 if any check fails; warnings do not fail. |

Progress and errors go to stderr; results go to stdout.

### Adding a profile

Add `profiles/<name>.yaml` (validated by `AgentProfile`; secrets are referenced by environment variable name, never
written). Give the model's prices in USD per million tokens, or cost reads $0 and `max_budget_usd` cannot stop the
agent (`cf doctor` warns):

```yaml
name: default
model:
  model: <model name as Vizhi names it>
  input_cost_per_mtok: 0.60
  output_cost_per_mtok: 2.40
limits: {max_iterations: 200, max_budget_usd: 2.0, max_wall_seconds: 1800}
```

### Letting Vizhi pick the model

`profiles/smart.yaml` asks for `vizhi/auto`: Vizhi judges how hard the task is and picks a cheap or a strong model
([D-100](docs/SMART_ROUTING.md)). It needs a Vizhi with smart routing and a "Smart routing" or "Any allowed model" key. It has no prices on
purpose: Vizhi reports each call's cost. It also uses `system_prompt: compact`, which any profile can.

Users can save their own Vizhi token on the plugin page, so that their tasks are charged to their own Vizhi project
(D-101): `cf secrets keygen --user-tokens` prints the two settings that turn it on.

### Adding a benchmark task

Add `evals/tasks/<id>.yaml` (`id`, `fixture`, `kind`, `expect`, `max_minutes`, `prompt`, `checks`, optional `notes`),
hidden checks in `evals/hidden/<id>/` (copied to `.cf-hidden/` only for the check stage), and a reference solution
in `evals/solutions/<id>.patch`. Verify it without a model with `evals/verify.py` (see that file).

## Running tasks on your own computer

A user can let their own computer (or a container on it) run their Code Factory tasks (D-44). Tasks are still created
and approved in Superfill, and Code Factory still pushes; the machine does the work in between.

```bash
# installs `codefactory` for this user, on macOS and Linux (uv, no root); run it again to update
curl -fsSL https://raw.githubusercontent.com/fillbeats/codefactory/main/install.sh | sh
codefactory login            # approve this computer in Superfill (check the code and the key's fingerprint)
codefactory up               # run your tasks here until Ctrl-C; reconnects by itself
codefactory run --id <task>  # run one queued task here now and show its progress (also: codefactory --id <task>)
codefactory tasks | logs --id <task> [-f] | approve --id <task> | cancel --id <task> | status | logout
```

Each task runs in a sandbox container on the machine (`--mode docker`, the default when Docker runs) or directly on
it in a folder of its own (`--mode host`, asks first). In Docker:

```bash
docker run -it --rm -v codefactory:/var/lib/codefactory <machine image> login
docker run -d --restart unless-stopped --cap-add NET_ADMIN -v codefactory:/var/lib/codefactory <machine image> up
```

A web app that a task leaves running opens on this computer (`http://app-….localhost:<port>/`, Docker mode) until its
time is over or the command ends; nobody else can reach it, and nothing of it goes through Code Factory (D-59).

In Superfill a task goes to a machine when the user says so (`machine: "laptop"`) or chose it under "Run tasks on" on
the plugin page, where they also see their machines and remove one. The whole guide, with what keeps it safe and how to
set it up: [docs/MACHINES.md](docs/MACHINES.md).

## Repository layout

```
packages/contracts   codefactory.contracts   Pydantic models shared by everything
packages/core        codefactory.core        settings, logging, errors, ids, clock
packages/sandbox     codefactory.sandbox     SandboxProvider and the Docker driver (only package that imports docker)
packages/repo        codefactory.repo        RepoSource: getting the repository into the sandbox
packages/agent       codefactory.agent       the OpenHands adapter (only package that imports openhands)
packages/runner      codefactory.runner      TaskRunner: composes sandbox, repo, agent, checks, artifacts
packages/acpmodel    codefactory.acpmodel    model over ACP: chat completions answered by an ACP agent (claude-acp, opencode-acp, codex-acp, antigravity-acp)
apps/cli             codefactory.cli         the `cf` command
apps/machine         codefactory.machine     the `codefactory` command: a user's own computer runs their tasks (D-44)
apps/worker          codefactory.worker      the worker, and the machine gateway (codefactory.worker.machines)
profiles/            agent profiles (YAML)
sandbox-image/       sandbox image; VERSION holds the beats pin
evals/               benchmark fixtures, tasks and results
```

Every package uses the `codefactory` namespace: there is no `__init__.py` in `src/codefactory/`, only in the leaf
package.

## The beats pin

`sandbox-image/VERSION` is the single record of which beats commit and agent-server version Code Factory uses (D-3).
The four `openhands-*` sources in `packages/agent/pyproject.toml` must use the same commit, and the root
`pyproject.toml` repeats beats' `constraint-dependencies` from that commit. A unit test fails if the installed SDK
version, the pinned commit and `VERSION` disagree. To upgrade: change all three together, run `uv lock`, rebuild the
sandbox image, and run the evals.

## Licence and contributing

Code Factory is **source available**, not open source: the code is public and may be used, changed and shared for any
noncommercial purpose under the [PolyForm Noncommercial License 1.0.0](LICENSE.md). Using it for a business, at work included,
needs our permission. What it is built on keeps its own licences ([NOTICE](NOTICE)).

Contributions are welcome: [CONTRIBUTING.md](CONTRIBUTING.md) says how, and which terms a contribution comes under.
