# WS-1 hand-off: Foundation and CLI

Owner of: root `pyproject.toml`, `Makefile`, `.github/`, `.python-version`, `.gitignore`, `README.md`,
`packages/contracts/`, `packages/core/`, `apps/cli/` (work plan §3).

## Status

| Milestone | State |
|---|---|
| Setup (§2): initial commit `91cb98b` on `main`, worktrees `codefactory-ws1/2/3` | done |
| **M1** skeleton | done on `ws1-foundation` (`f79f9fb`), waiting for review and merge |
| **M2** contracts + core | done on `ws1-m2-contracts-core` (stacked on M1), waiting for review and merge |
| **M6** cli | done on `ws1-m6-cli` (stacked on M2), against fakes; lights up as WS-2/WS-3 merge (see WS1-R2, R3) |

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

### M2 contents

- `codefactory.contracts` (`models.py`): every model in brief §3.5 plus `ErrorInfo`, `CONTRACT_VERSION = "1.0.0"`,
  `TERMINAL_STATUSES` / `TaskStatus.is_terminal`, `CheckResult.passed`. Inputs forbid unknown fields; outputs ignore
  them (older readers can read newer records); all models are frozen; every field has a description (tested).
- `codefactory.core`: `Settings` (+ `require_vizhi()`), `lookup_env()` / `lookup_secret()`, `configure_logging()`,
  `get_logger()`, `log_context()`, `redact_value()` / `redact_record()` / `redact_text()`, the error hierarchy,
  `new_id()` (UUIDv7, ordered within a millisecond and across threads), `Clock` / `SystemClock`, and
  `codefactory.core.testing.FakeClock`.
- 106 new unit tests. Contracts are now **frozen** (work plan §5): changes go through a request to WS-1.
- **Contracts 1.1.0** (additive, on the same branch): `ModelRef.input_cost_per_mtok` / `output_cost_per_mtok`
  (WS-3 request R1: LiteLLM does not know Vizhi's model names, so without prices cost reads $0 and the budget limit
  never fires), and `TaskSpec.hidden_checks_dir` plus `HIDDEN_CHECKS_DIRNAME = ".cf-hidden"` (so `cf eval` can hand the
  benchmark's hidden checks to the runner; see request WS1-R1).

### What WS-2 and WS-3 should know about M2

- **`TaskSpec.limits` is `LimitOverrides`, not `Limits`** (deviation 7 below). Resolve with
  `profile.limits.with_overrides(spec.limits)`.
- **JSON for `TaskSpec.repo` must include `"kind": "local"`.** Building `LocalRepoSource(path=...)` in code needs no
  `kind`.
- **Read a profile's model URL and key with `lookup_env(ref.base_url_env)` / `lookup_secret(ref.api_key_env)`**, not
  `os.environ`. Values that live only in `.env` are not in `os.environ`.
- **`Settings.allow_version_mismatch`** (`CF_ALLOW_VERSION_MISMATCH`) is the override for the D-3 version check.
- **Use `redact_record()` on every stored event and raw record** (brief §4.6). Under secret-looking keys it replaces
  text but keeps numbers, so `prompt_tokens` survives.
- **`TaskEvent.summary` is normalized to one line and cut to 300 characters by the model itself**, so the mapper cannot
  fail on a long message.
- **Logs go to stderr**, so `cf run --json` keeps stdout clean.
- **Not in contracts, by design:** `SandboxInfo`, `AgentOutcome`, `RepoBaseline` and `SandboxFiles` belong to their
  owning packages (sandbox, agent, repo). Ask if one of them needs to cross a package boundary as data.

### M6 contents

- `cf run`, `cf eval`, `cf doctor`, `cf profiles`, `cf sandbox ls` / `rm ID…` / `rm --expired` / `rm --all`, with the
  options and exit codes of brief §4.7. README documents them, plus how to add a profile or a benchmark task.
- The CLI depends only on its own small interfaces (`apps/cli/.../ports.py`). `services.py` finds the real classes
  by name at run time, so nothing breaks before they are merged: each command that needs a missing component exits 2
  naming it and its owner, and `cf doctor` shows it as a failed line.
- Ctrl-C (`interrupts.py`): 1st press sets the runner's cancel event; 2nd press cancels the run and, within 15 s,
  lets the runner's own clean-up and a fallback (destroy every sandbox labelled with the task id) both try; 3rd press
  exits at once and says how to find leftovers. Tested with simulated presses and with real SIGINTs against a `cf run`
  subprocess.
- `cf doctor` includes R1's warning (budget set, model prices missing) and fails on a placeholder model name
  (`CHANGE_ME`, `placeholder`, `TODO`, `<…>`, `set_model`).
- `cf eval` reads WS-2's task format (a verbatim copy of `node-api-health.yaml` is in the tests), runs tasks ×
  repeats with at most `--parallel` at once, stops starting new runs after Ctrl-C, and writes
  `evals/results/<date>-<profile>.md` (rows per run; success rate, median and p90 time, median cost). It never
  overwrites a results file.
- 81 new tests (212 in total).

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
7. **`TaskSpec.limits: LimitOverrides`** (all fields optional, None = keep the profile's value) instead of `Limits`.
   The brief's "task overrides profile field by field when set" cannot rely on Pydantic's `model_fields_set`: after a
   JSON round trip every field counts as set (verified), so a task stored in a queue or database (step 3) would
   silently replace the profile's limits with the defaults. Cost: a task cannot remove the profile's budget ceiling;
   only a profile can say "no ceiling".
8. **Additive to the brief:** `ErrorInfo` (named in `RunResult` but not defined), `CONTRACT_VERSION`,
   `Settings.allow_version_mismatch` (§4.4 needs a setting), `Settings.require_vizhi()`, `lookup_env` / `lookup_secret`,
   `FakeClock`. Timestamps are `AwareDatetime` (naive times rejected).
9. **Redaction extends "bearer-shaped"** to well-known key shapes: `sk-…`, `ghp_…` / `gho_…`, `github_pat_…`, JWTs.
10. **`cf doctor` reads the profile's own env var names** (`ModelRef.base_url_env`, `api_key_env`) through
    `lookup_env`, not `Settings.vizhi_*`, so it checks exactly what the agent will use.
11. **`cf run` resolves the profile before building the runner**, so an unknown profile fails (exit 2) before any
    sandbox exists.
12. **`cf eval` success for `expect: explanation`** (WS-2's ambiguous task): agent finished, no files changed, every
    check passed. For `expect: changes`: status `succeeded`.
13. **`CF_CLI_SERVICES=module:factory`** swaps every component for a factory's. It is a test and development hook,
    used by the subprocess signal tests (`codefactory.cli.testing:services_from_env`).
14. **Results tables say when prices are missing**, since then costs (and the median cost) read $0.

## Requests to other workstreams

| Id | To | Request | Why | State |
|---|---|---|---|---|
| WS1-R1 | WS-3 | In `TaskRunner`, when `spec.hidden_checks_dir` is set: after the diff is collected and before the checks, upload that directory to `<workdir>/.cf-hidden/` (the name is `HIDDEN_CHECKS_DIRNAME`). It must not appear in `diff.patch`. | WS-2's eval tasks run hidden checks from `.cf-hidden/` (`evals/verify.py` already stages them there); `cf eval` sets the field. | open |
| WS1-R2 | WS-3 | In `codefactory.runner`: (a) `ProfileStore(profiles_dir: Path)` with `get(name) -> AgentProfile` (unknown → `ConfigError` listing the available ones) and `list() -> list[AgentProfile]`; (b) a composition root `build_task_runner(settings: Settings, *, console: bool, keep_sandbox: bool) -> TaskRunner` that wires the Docker provider, `OpenHandsEngine`, repo sources, `ProfileStore`, sinks (`ConsoleSink` only when `console`; always `JsonlSink`) and `LocalArtifactStore(settings.artifacts_dir)`. `TaskRunner.run(spec, *, cancel)` as in brief §4.6. | `cf` looks these up by name (`apps/cli/.../services.py`); with them merged, `cf run`, `cf eval` and `cf profiles` work with no CLI change. `console=False` is used for `--json` and `cf eval`. | open |
| WS1-R3 | WS-2 | In `codefactory.sandbox`: `DockerSandboxProvider()` constructible with no arguments; `SandboxInfo` with attributes `id`, `task_id: str \| None`, `owner: str \| None`, `status: str`, `expires_at: datetime \| None` (aware); `list(*, owner=None)` and idempotent `destroy(id)` as in brief §4.2; plus two async methods for `cf doctor`: `docker_version() -> str` (raises `SandboxError(code="docker_unavailable")`) and `image_labels(image) -> dict[str, str] \| None` (None when the image is absent). | `cf sandbox`, the doctor's Docker lines, and the second Ctrl-C's fallback clean-up (destroy by `task_id`) use these. Only `sandbox` may import `docker`. The doctor already reads your `codefactory.agent_server_version` label. | open |

## Requests received

| Id | From | Request | State |
|---|---|---|---|
| R1 | WS-3 | `ModelRef.input_cost_per_mtok` / `output_cost_per_mtok`, `CONTRACT_VERSION` minor bump, `cf doctor` warns on a budget without prices | done: contract 1.1.0 on `ws1-m2-contracts-core`, doctor warning on `ws1-m6-cli` |

## Unverified

- CI has not run yet: `origin` (`fillbeats/codefactory`) is empty, so `ci.yml` is untested on GitHub.
- The CLI has run only against fakes. Real `cf run` / `cf eval` / `cf doctor` runs wait on WS1-R2 and WS1-R3; the
  names `services.py` looks up must match what WS-2 and WS-3 build (or tell WS-1 and the lookup changes).
- `check_tool_calling` is called with `base_url`, `api_key`, `model` only (it is in WS-3's worktree, not yet merged).
- `gh` is not installed on this machine; pull requests have to be opened by hand (or after `brew install gh`).

## Open questions for the user

- `main` must be pushed to `origin` before any pull request can target it (only the user pushes `main`).
