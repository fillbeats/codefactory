# WS-1 hand-off: Foundation and CLI

Owner of: root `pyproject.toml`, `Makefile`, `.github/`, `.python-version`, `.gitignore`, `README.md`,
`packages/contracts/`, `packages/core/`, `apps/cli/` (work plan §3).

## Status

| Milestone | State |
|---|---|
| Setup (§2): initial commit `91cb98b` on `main`, worktrees `codefactory-ws1/2/3` | done |
| **M1** skeleton | done on `ws1-foundation`, waiting for review and merge |
| **M2** contracts + core | next |
| **M6** cli | after M2 |

### M1 contents

- `uv` workspace (`packages/*`, `apps/*`), Python 3.12, seven packages with the `codefactory` namespace layout and
  the `uv_build` backend. A plain `uv sync` installs every member (they are in the root `dev` group).
- beats pinned at `e677905b39d15d3a112caa5f046aa98a39c72a1a` (SDK 1.73.1), recorded in `sandbox-image/VERSION`.
  `packages/agent/tests/test_beats_pin.py` checks the installed versions and the pyproject `rev` against it.
- ruff, pyright strict, pytest (`docker` and `llm` markers deselected by default), import-linter with the layer
  contract and the two "only X imports Y" contracts. Each was checked to fail on a planted violation.
- `Makefile` (`lint`, `format`, `typecheck`, `arch`, `test`, `test-docker`, `check`) and `.github/workflows/ci.yml`
  (check job; docker job that builds the image once `sandbox-image/build.sh` exists).
- `cf --version` entry point.

## Decisions and deviations from the brief

1. **`openhands-agent-server` is a direct, git-pinned dependency of `codefactory-agent`.** `openhands-workspace`
   depends on it; without a direct pin uv could take it from PyPI at another version. All four beats packages now
   come from the same commit.
2. **Root `constraint-dependencies` mirror beats' at the pinned commit** (e.g. `litellm==1.108.3`). Constraints of a
   git dependency's workspace do not apply to us. They must be updated with the beats pin (README, "The beats pin").
3. **`exclude-newer = "7 days"`**, the same supply-chain guardrail beats uses.
4. **`ruff format` excludes `*.md`.** Ruff 0.17 formats Python code blocks inside Markdown and wanted to rewrite the
   brief, which nobody may edit directly.
5. **`codefactory-sandbox` already depends on `docker`** and `codefactory-agent` on the beats packages, so the
   import-linter "only X imports Y" contracts and the pin test are meaningful from M1. WS-2 and WS-3 own those
   packages from here on.
6. `make test-docker` treats "no tests collected" as success until the first docker tests exist.

## Requests to other workstreams

None yet.

## Unverified

- CI has not run yet: `origin` (`fillbeats/codefactory`) is empty, so `ci.yml` is untested on GitHub.
- `gh` is not installed on this machine; pull requests have to be opened by hand (or after `brew install gh`).

## Open questions for the user

- `main` must be pushed to `origin` before any pull request can target it (only the user pushes `main`).
