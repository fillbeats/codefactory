# Code Factory

Code Factory turns a coding request into a finished, reviewed change in a GitHub repository. It runs the beats
(OpenHands) coding agent in an isolated sandbox, checks the result, and pushes after the user approves. It is offered
to users as a plugin in Superfill, on web and mobile.

**Status:** step 0 (repository foundation). The workspace, tooling, CI and package skeletons exist; the agent runner
is being built as described in [`docs/briefs/01-foundation-and-agent-runner.md`](docs/briefs/01-foundation-and-agent-runner.md).

| Document | What it covers |
|---|---|
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | System context, components, code structure, task lifecycle, security, scale, roadmap |
| [`docs/DECISIONS.md`](docs/DECISIONS.md) | Decisions and their reasons |
| [`docs/briefs/`](docs/briefs/) | One build brief per step, and the work plan for parallel sessions |
| [`docs/handoffs/`](docs/handoffs/) | Status, decisions and requests from each workstream |
| [`AGENTS.md`](AGENTS.md) | Rules for coding agents working in this repository |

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
| `uv run cf --version` | The `cf` command. Its commands (`run`, `eval`, `doctor`, `sandbox`, `profiles`) arrive with brief 01 |

Tests marked `llm` need a real model and run only by hand: `uv run pytest -m llm`.

## Repository layout

```
packages/contracts   codefactory.contracts   Pydantic models shared by everything
packages/core        codefactory.core        settings, logging, errors, ids, clock
packages/sandbox     codefactory.sandbox     SandboxProvider and the Docker driver (only package that imports docker)
packages/repo        codefactory.repo        RepoSource: getting the repository into the sandbox
packages/agent       codefactory.agent       the OpenHands adapter (only package that imports openhands)
packages/runner      codefactory.runner      TaskRunner: composes sandbox, repo, agent, checks, artifacts
apps/cli             codefactory.cli         the `cf` command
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
