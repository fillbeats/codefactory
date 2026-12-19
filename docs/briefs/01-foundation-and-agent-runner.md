# Build brief 01: Foundation and Agent Runner (steps 0 and 1)

This brief is for the coding agents that will build it. Read [`AGENTS.md`](../../AGENTS.md),
[`ARCHITECTURE.md`](../ARCHITECTURE.md) and [`DECISIONS.md`](../DECISIONS.md) first. When this brief and those
documents disagree, stop and say so in the hand-off instead of guessing.

## 1. Goal

At the end of this brief, one command runs a coding task end to end in an isolated container and shows what
changed:

```bash
uv run cf run --repo ./evals/fixtures/node-api --task "Add GET /health that returns {\"ok\": true}, with a test"
```

That command starts a sandbox from our image, copies the repository in, runs the beats coding agent on a Vizhi
model, streams its steps to the terminal, runs the check commands, prints the diff, saves everything under
`.cf/runs/<task-id>/`, and destroys the sandbox.

A second command, `cf eval`, runs a fixed set of benchmark tasks and writes a results table. **That table is the
main output of step 1.** It tells us whether the agent, on the chosen model, is good enough to build the rest on.

Nothing here talks to GitHub, Superfill, a database or a queue. Those come in later steps. But every interface built
here is the one later steps will use, so build them as described.

## 2. Out of scope

- GitHub, cloning, branches, commits, pushes (step 2).
- HTTP API, queue, Postgres, Redis (step 3).
- Superfill integration (step 4).
- Approval, secrets vault, network allow-list, model proxy (step 5).
- Kubernetes (step 6).
- A browser tool for the agent. Keep it off; it makes the image and runs heavier.

## 3. Step 0: repository foundation

### 3.1 Workspace

- Root `pyproject.toml` declares a `uv` workspace with members `packages/*` and `apps/*`, and holds the shared tool
  configuration (ruff, pyright, pytest, import-linter). `.python-version` is `3.12`.
- Each package has its own `pyproject.toml` and a `src/` layout with the `codefactory` **namespace package** (no
  `__init__.py` in `src/codefactory/`, only in the leaf package), plus its own `tests/`:

```
packages/contracts/
  pyproject.toml            name = "codefactory-contracts"
  src/codefactory/contracts/__init__.py
  tests/
```

- Packages: `codefactory-contracts`, `codefactory-core`, `codefactory-sandbox`, `codefactory-repo`,
  `codefactory-agent`, `codefactory-runner`. App: `codefactory-cli` (module `codefactory.cli`, console script `cf`).
- Inter-package dependencies use `[tool.uv.sources] … = { workspace = true }`.

### 3.2 The beats dependency (D-3)

- `codefactory-agent` depends on `openhands-sdk`, `openhands-tools` and `openhands-workspace`, installed from git:

```toml
[tool.uv.sources]
openhands-sdk       = { git = "https://github.com/fillbeats/beats", subdirectory = "openhands-sdk",       rev = "<commit>" }
openhands-tools     = { git = "https://github.com/fillbeats/beats", subdirectory = "openhands-tools",     rev = "<commit>" }
openhands-workspace = { git = "https://github.com/fillbeats/beats", subdirectory = "openhands-workspace", rev = "<commit>" }
```

- Use the commit currently checked out in `../beats` (`git -C ../beats rev-parse HEAD`). Its packages are version
  `1.73.1`.
- Record the pinned commit and version in one place, `sandbox-image/VERSION` (`BEATS_COMMIT=…`,
  `AGENT_SERVER_VERSION=1.73.1`). The image build reads it, and a test asserts that the installed `openhands-sdk`
  version equals `AGENT_SERVER_VERSION`.
- If `fillbeats/beats` is private, document in the README how to authenticate (for example with `gh auth setup-git`).
  Do not vendor the code.

### 3.3 Tooling and CI

| Tool | Use | Setting |
|---|---|---|
| ruff | lint + format | line length 120; rule sets `E,F,I,B,UP,SIM,RUF,ASYNC,S` (security rules on, with `S101` allowed in tests) |
| pyright | types | `strict` for `packages/*` and `apps/*`; untyped third-party imports allowed only in `codefactory.agent` and `codefactory.sandbox` |
| pytest | tests | `pytest-asyncio` in auto mode; markers `docker` (needs Docker) and `llm` (needs a real model), both skipped by default |
| import-linter | architecture | the layer and independence contracts in ARCHITECTURE.md §3, plus "only `codefactory.agent` imports `openhands`" and "only `codefactory.sandbox` imports `docker`" |

Root `Makefile` targets, documented in the README (AGENTS.md refers to them):
`lint` (ruff check + format check), `typecheck`, `test` (unit), `test-docker`, `arch` (import-linter), `check`
(all of these except docker tests).

GitHub Actions workflow `ci.yml` on push and PR: `uv sync --frozen`, lint, typecheck, arch, unit tests. A second job
runs the `docker` tests (GitHub's Ubuntu runners have Docker) and builds the sandbox image. `llm` tests never run in
CI.

### 3.4 `codefactory.core`

- `settings.py`: `Settings` (pydantic-settings, env prefix `CF_`, also reads a local `.env`). Step 1 fields:

| Field | Env | Default | Notes |
|---|---|---|---|
| `vizhi_base_url` | `CF_VIZHI_BASE_URL` | none | API host, e.g. `https://api.vizhiops.gtools.in` |
| `vizhi_api_key` | `CF_VIZHI_API_KEY` | none | `SecretStr`. A **dedicated** Code Factory token (D-8) |
| `sandbox_image` | `CF_SANDBOX_IMAGE` | `codefactory-sandbox:local` | |
| `artifacts_dir` | `CF_ARTIFACTS_DIR` | `.cf/runs` | |
| `profiles_dir` | `CF_PROFILES_DIR` | `profiles` | |
| `log_level` | `CF_LOG_LEVEL` | `INFO` | |
| `log_format` | `CF_LOG_FORMAT` | `console` | `console` or `json` |

- `logging.py`: structlog configured once (`configure_logging(settings)`). Console renderer for humans, JSON for
  services. Context variables bind `task_id` and `sandbox_id` to every line. A processor removes values of any key
  matching `key|token|secret|password|authorization` and anything shaped like a bearer token, as a last line of
  defence.
- `errors.py`: one base `CodeFactoryError(code: str, message: str, retryable: bool)` and subclasses for sandbox,
  repo, agent, config and limit errors. `message` is always safe to show a user.
- `ids.py`: `new_id()` returns a UUIDv7 string (time-ordered; Python 3.12 has no `uuid7`, so implement it in about 15
  lines, with a test for ordering and format).
- `clock.py`: `Clock` protocol with `now()` and `monotonic()`, and a `SystemClock`. Code that measures time or
  deadlines takes a clock, so tests can control it.

### 3.5 `codefactory.contracts`

Pydantic v2 models, `frozen=True` where they are values, `extra="forbid"` on inputs. Every field has a description.
`contracts` imports nothing from Code Factory and nothing except Pydantic.

```python
class Limits(BaseModel):
    max_iterations: int = 200            # agent steps per run
    max_budget_usd: float | None = 2.0   # hard cost ceiling, enforced by the agent-server
    max_wall_seconds: int = 1800         # enforced by the runner

class LocalRepoSource(BaseModel):
    kind: Literal["local"] = "local"
    path: str                             # absolute path on the machine running the runner
    exclude: list[str] = ["node_modules", ".venv", "dist", "build", ".next", "__pycache__"]

RepoSourceSpec = Annotated[LocalRepoSource, Field(discriminator="kind")]   # GitHub variant added in step 2

class TaskSpec(BaseModel):
    id: str                               # UUIDv7
    prompt: str
    repo: RepoSourceSpec
    profile: str = "default"
    limits: Limits = Limits()
    checks: list[str] = []                # shell commands run in the repo after the agent finishes

class ModelRef(BaseModel):
    model: str                            # as Vizhi names it
    base_url_env: str = "CF_VIZHI_BASE_URL"
    api_key_env: str = "CF_VIZHI_API_KEY"
    temperature: float | None = None
    max_output_tokens: int | None = None

class AgentProfile(BaseModel):
    name: str
    model: ModelRef
    tools: list[Literal["terminal", "file_editor", "task_tracker"]] = ["terminal", "file_editor", "task_tracker"]
    condenser: bool = True
    prompt_additions: str = ""            # appended to the task framing prompt
    limits: Limits = Limits()             # defaults; TaskSpec.limits overrides field by field when set

class NetworkPolicy(BaseModel):
    mode: Literal["open"] = "open"        # "allowlist" added in step 5

class SandboxSpec(BaseModel):
    image: str
    cpus: float = 2.0
    memory_mb: int = 4096
    pids_limit: int = 1024
    network: NetworkPolicy = NetworkPolicy()
    env: dict[str, str] = {}              # non-secret only
    labels: dict[str, str] = {}
    ttl_seconds: int = 3600

class SandboxHandle(BaseModel):
    id: str
    provider: str                         # "docker"
    url: str                              # base URL of the agent-server
    session_key: SecretStr
    created_at: datetime
    expires_at: datetime

class TaskEventKind(StrEnum):
    status = "status"; agent_message = "agent_message"; plan = "plan"
    command = "command"; command_output = "command_output"; file_edit = "file_edit"
    check = "check"; error = "error"; metric = "metric"; other = "other"

class TaskEvent(BaseModel):
    task_id: str
    seq: int                              # 1, 2, 3… per task, no gaps
    at: datetime
    kind: TaskEventKind
    summary: str                          # one line, ≤ 300 chars, safe to show a user
    data: dict[str, Any] = {}             # small and redacted; full detail lives in artifacts

class TaskStatus(StrEnum):
    provisioning = "provisioning"; preparing_repo = "preparing_repo"; running_agent = "running_agent"
    checking = "checking"; succeeded = "succeeded"; failed = "failed"; cancelled = "cancelled"
    timed_out = "timed_out"; budget_exceeded = "budget_exceeded"

class CheckResult(BaseModel):
    command: str; exit_code: int | None; duration_s: float; output_tail: str; timed_out: bool = False

class DiffStats(BaseModel):
    files_changed: int; insertions: int; deletions: int; files: list[str]

class RunMetrics(BaseModel):
    duration_s: float; agent_duration_s: float; iterations: int | None
    prompt_tokens: int | None; completion_tokens: int | None; cost_usd: float | None; model: str

class RunResult(BaseModel):
    task_id: str
    status: TaskStatus                    # a terminal value
    agent_finished: bool                  # the agent said it was done (vs. stopped by a limit)
    summary: str | None                   # the agent's final message
    diff_stats: DiffStats | None
    checks: list[CheckResult]
    metrics: RunMetrics
    error: ErrorInfo | None               # { code, message }
    artifacts_path: str
```

Adjust names only if something does not work, and record why in the hand-off. These shapes are what steps 2–4 build
on.

## 4. Step 1: the agent runner

### 4.1 Sandbox image (`sandbox-image/`)

- `Dockerfile`:
  - `ARG AGENT_SERVER_IMAGE=ghcr.io/openhands/agent-server:${AGENT_SERVER_VERSION}-python`, then `FROM` it. The
    upstream image already has Python, Node, git and tini, runs as user `openhands` (UID 10001), and has
    `/workspace/project`.
  - As root, add only what the agent commonly needs and the base lacks: `ripgrep`, `jq`, `curl`, `build-essential`,
    `unzip`, and corepack-enabled `pnpm` and `yarn`. Clean apt lists. Switch back to `USER openhands`.
  - Set `git config --system` defaults: `user.name "Code Factory"`, `user.email "codefactory@localhost"`,
    `init.defaultBranch main`, `safe.directory /workspace/project`.
  - Do not change the entrypoint.
- `build.sh`: reads `VERSION`, builds for the host platform, tags `codefactory-sandbox:<AGENT_SERVER_VERSION>-<short
  beats commit>` and `codefactory-sandbox:local`.
- `README.md`: what is in the image, how to rebuild, and the rule from D-3 (bump SDK and image together).

### 4.2 `codefactory.sandbox`

```python
class SandboxProvider(Protocol):
    name: str
    async def create(self, spec: SandboxSpec, *, owner: str, task_id: str) -> SandboxHandle: ...
    async def wait_ready(self, handle: SandboxHandle, *, timeout_s: float = 120) -> None: ...
    async def destroy(self, sandbox_id: str) -> None: ...          # idempotent; missing is not an error
    async def list(self, *, owner: str | None = None) -> list[SandboxInfo]: ...
    async def logs(self, sandbox_id: str, *, tail: int = 200) -> str: ...
```

`DockerSandboxProvider` (with the `docker` Python SDK; calls run in threads, D-7):

- Session key: `secrets.token_urlsafe(32)`, passed to the container as `SESSION_API_KEY` through the environment,
  never on a command line.
- Container: `--rm` equivalent (`auto_remove=True`), `nano_cpus`, `mem_limit`, `memswap_limit` equal to
  `mem_limit` (no swap), `pids_limit`, `ulimits nofile=65536`, `security_opt=["no-new-privileges"]`,
  `cap_drop=["ALL"]`. If the agent-server fails to start with all capabilities dropped, add back only the specific
  ones it needs and record them in the hand-off.
- Port 8000 in the container published to a free port on `127.0.0.1` only. Read the assigned port back from Docker;
  do not pick it yourself (no race).
- Labels: `codefactory.managed=true`, `codefactory.owner`, `codefactory.task_id`, `codefactory.expires_at` (ISO
  time), plus `spec.labels`.
- `wait_ready`: poll `GET /ready` (then `/server_info`) with backoff until ready or timeout. On timeout, include the
  last 50 log lines in the error (redacted) and destroy the container.
- `list` and `destroy` find containers by the `codefactory.managed` label. `cf sandbox rm --expired` destroys
  containers whose `expires_at` has passed. This is the first version of the reaper.
- Docker not running → `SandboxError(code="docker_unavailable")` with a clear message.

Also provide `FakeSandboxProvider` in `codefactory.sandbox.testing` for unit tests elsewhere.

### 4.3 `codefactory.repo`

```python
class RepoSource(Protocol):
    async def materialize(self, target: SandboxFiles, *, workdir: str) -> RepoBaseline: ...
```

`SandboxFiles` is a small protocol defined in `codefactory.repo` (upload a file, execute a command). The runner
passes an adapter over the agent's workspace, so `repo` does not import `agent` or `openhands`.

`LocalRepoSource`:

1. Refuse paths that do not exist, are not directories, or are larger than 200 MB after exclusions
   (`repo_too_large`).
2. Build a tar.gz in a temporary file. Include `.git` if present. Skip `exclude` patterns. Skip symlinks that point
   outside the repo.
3. Upload it to the sandbox, extract it into `/workspace/project`, delete the archive.
4. Baseline: if there is no `.git`, run `git init`. Then `git add -A && git commit --allow-empty -m "codefactory:
   baseline" --no-verify`, and record the commit SHA as the baseline. The diff later is "baseline → working tree".
   This baseline commit exists only inside the sandbox.

`RepoBaseline` holds `workdir`, `baseline_sha` and `had_git: bool`.

### 4.4 `codefactory.agent` (the only OpenHands adapter, D-2)

```python
class AgentSession(Protocol):
    async def start(self, *, prompt: str) -> None: ...
    def events(self) -> AsyncIterator[TaskEvent]: ...        # normalized, in order, ends when the run ends
    async def wait(self) -> AgentOutcome: ...                # finished | stopped_by_limit | error, with summary + metrics
    async def cancel(self) -> None: ...                      # pause the agent; idempotent
    async def close(self) -> None: ...

class AgentEngine(Protocol):
    async def open(self, *, sandbox: SandboxHandle, profile: AgentProfile, limits: Limits,
                   task_id: str, workdir: str) -> tuple[AgentSession, SandboxFiles]: ...
```

`OpenHandsEngine`:

- **Version check (D-3):** read `/server_info` through `RemoteWorkspace.get_server_info()`. If its version differs
  from the installed `openhands-sdk` version, raise `AgentError(code="version_mismatch")`, unless the settings
  explicitly allow it.
- **Workspace:** `RemoteWorkspace(host=sandbox.url, api_key=<session key>, working_dir=workdir)`. Expose it as
  `SandboxFiles` (upload, execute) for `repo` and the checks runner.
- **LLM:** build `openhands.sdk.LLM` from the profile: model as Vizhi names it, routed as an OpenAI-compatible
  provider (check how the SDK and LiteLLM expect an OpenAI-compatible base URL, usually an `openai/` prefix on the
  model with `base_url`), `api_key` as `SecretStr` from the env variable the profile names,
  `native_tool_calling=True`, and `extra_headers={"X-Vizhi-Tags": "codefactory,task-<id>,profile-<name>"}` for cost
  tracking. Verify with the doctor command (§4.7) that a tool call really round-trips through Vizhi.
- **Agent:** build it the way `openhands.tools.preset.default.get_default_agent` does, but with only the tools the
  profile lists, the browser off, and the condenser per profile. Prefer calling the SDK's own helpers over copying
  their code, so upstream improvements flow in.
- **Conversation:** `Conversation(agent=…, workspace=…, callbacks=[…], max_iteration_per_run=limits.max_iterations,
  max_budget_per_run=limits.max_budget_usd)`. That gives a `RemoteConversation`. Send the framed prompt (§4.5),
  then `run()` in a worker thread. SDK callbacks run on another thread; push them into an `asyncio.Queue` with
  `loop.call_soon_threadsafe`.
- **Cancel:** `conversation.pause()`, then let `run()` return. Never leave a running thread behind after `close()`.
- **Event mapping:** map SDK events to `TaskEvent` in a pure function in `mapping.py`, with tests on recorded
  samples. Inspect `openhands.sdk.event` for the real classes; do not guess names. Target mapping:

| Agent did | TaskEvent kind | summary example |
|---|---|---|
| ran a terminal command | `command` | `npm test` |
| got command output | `command_output` | `exit 1 · 3 failing` (output tail in `data`, capped at 2,000 chars) |
| edited or created a file | `file_edit` | `edited src/server.js` |
| updated its task list | `plan` | `3 of 5 steps done` |
| wrote a message | `agent_message` | first 300 chars |
| error from agent or model | `error` | safe message |
| anything else | `other` | class name |

- **Artifacts:** also write every raw SDK event, serialized, to `raw-events.jsonl` through the sink the runner
  passes in. The mapping must never throw; an event it cannot map becomes `other`.
- **Metrics:** take tokens and cost from the conversation's stats at the end (`conversation_stats` /
  combined metrics). Leave a value `None` when the SDK does not provide it; never invent one.

Also provide `ScriptedAgentEngine` in `codefactory.agent.testing`: it replays a list of `TaskEvent`s and an outcome,
so `runner` can be tested without OpenHands or a model.

### 4.5 The task framing prompt

A template in `codefactory/agent/prompts/task.md`, filled at run time:

```
You are working in a software repository at {workdir}.

Task:
{prompt}

How to work:
- Explore the repository first and follow its existing conventions, structure and style.
- Make the complete change the task asks for, including tests when the repository has tests.
- Run the relevant build, lint and test commands and fix what you broke before finishing.
- Do not commit, push, or change git configuration or history. Leave your changes in the working tree.
- Do not read, print or send environment variables, credentials or files outside the repository.
- If the task is unclear or impossible, stop and explain why instead of guessing.

When you finish, reply with a short summary: what you changed, which files, how you verified it, and anything left
undone.
{prompt_additions}
```

### 4.6 `codefactory.runner`

```python
class TaskRunner:
    def __init__(self, *, sandboxes: SandboxProvider, engine: AgentEngine, repo_sources: RepoSourceFactory,
                 profiles: ProfileStore, sinks: list[EventSink], artifacts: ArtifactStore,
                 settings: Settings, clock: Clock): ...
    async def run(self, spec: TaskSpec, *, cancel: asyncio.Event | None = None) -> RunResult: ...
```

`run` performs these steps, emitting a `status` event at each one:

1. **provisioning:** resolve the profile, merge limits (task overrides profile), create the sandbox, wait until it
   is ready.
2. **preparing_repo:** open the agent engine (which also gives `SandboxFiles`), materialize the repo, record the
   baseline.
3. **running_agent:** start the session, forward its events to every sink, and wait for the first of: agent done,
   `max_wall_seconds` reached (→ cancel → `timed_out`), `cancel` set (→ `cancelled`), or the budget exceeded
   (→ `budget_exceeded`; detect it from the SDK's error or state, not from text).
4. **collecting:** `git add -A` (inside the sandbox), then the diff and stats against the baseline (binary files
   listed, not inlined). Save `diff.patch`. Cap the stored diff at 5 MB and mark truncation.
5. **checking:** run each `spec.checks` command in the workdir with a per-command timeout (default 600 s). Emit a
   `check` event per command and save the full output to `checks/<n>.log`.
6. **finish:** status `succeeded` when the agent finished, the diff is not empty, and every check passed (exit 0).
   Otherwise `failed`, with `error.code` `no_changes`, `checks_failed` or `agent_error`. Write `result.json`.
7. **always** (in `finally`, also on Ctrl-C and errors): close the session and destroy the sandbox, unless
   `keep_sandbox=True` (debug only, logged as a warning with the sandbox id).

Sinks and artifacts:

- `EventSink` protocol: `async emit(event: TaskEvent)`, `async raw(record: dict)`, `async close()`.
  Implementations: `ConsoleSink` (pretty, one line per event, colours by kind, a spinner while the agent thinks)
  and `JsonlSink` (`events.jsonl` and `raw-events.jsonl`).
- `ArtifactStore` protocol with `LocalArtifactStore(root)`: `.cf/runs/<task-id>/` containing `task.json`,
  `events.jsonl`, `raw-events.jsonl`, `diff.patch`, `checks/`, `result.json`, `sandbox.log` (the last 500 container
  log lines, captured before destroy).
- `seq` numbers are assigned by the runner, starting at 1, with no gaps.
- Every stored event and artifact passes through the same redaction as the logs.

`ProfileStore` loads and validates `profiles/*.yaml`. An unknown profile → `ConfigError` listing the available ones.

### 4.7 CLI (`apps/cli`, command `cf`, built with Typer)

| Command | Does |
|---|---|
| `cf run --repo PATH --task TEXT [--task-file F] [--profile NAME] [--check CMD]… [--max-minutes N] [--max-usd X] [--keep-sandbox] [--json]` | One task as in §1. Exit code 0 on `succeeded`, 1 on `failed`, 2 on configuration errors, 130 on Ctrl-C. `--json` prints `RunResult` only. |
| `cf eval [--profile NAME] [--only ID]… [--parallel N] [--repeat K]` | Run the benchmark (§5) and write the results table. |
| `cf doctor` | Check: Docker reachable; sandbox image present; image version equals SDK version; Vizhi reachable with the key; the profile's model answers; **a native tool call round-trips** (a one-tool request must come back with `tool_calls`). Print a pass/fail line for each with a fix hint. |
| `cf sandbox ls` / `cf sandbox rm ID` / `cf sandbox rm --expired` / `cf sandbox rm --all` | Manage Code Factory containers (by label only). |
| `cf profiles` | List profiles with model and limits. |

Ctrl-C during `cf run`: the first press cancels the agent and cleans up (show "Stopping…"). A second press exits at
once but still tries to destroy the sandbox.

### 4.8 Profiles

`profiles/default.yaml`, using the model the team chooses as `MODEL_CODE` on Vizhi. Until it is chosen, use a
placeholder and make `cf doctor` explain that it must be set. Add one or two more profiles for comparison in the
evals, for example a cheaper model. Limits: 200 iterations, USD 2, 30 minutes.

## 5. Benchmark (`evals/`)

The purpose is a fair, repeatable answer to "is this good enough?".

- **Fixtures** in `evals/fixtures/`: small, self-contained repositories that need **no package installation**, so
  results measure the agent and not the network:
  - `node-api`: an HTTP API on Node's built-in `http` module, with tests on `node:test`.
  - `python-cli`: a command-line tool in the standard library, with tests on `unittest`.
  - `web-ui`: a static HTML/CSS/JS page with logic in a module and tests on `node:test` (no browser).
- **Tasks** in `evals/tasks/*.yaml`, at least 8 across the fixtures: one feature with a test, one bug fix (a
  seeded bug with a failing test), one refactor that keeps tests green, one UI change, one task that needs reading
  several files, one with an ambiguous request where the right outcome is a clear explanation. Each task has
  `id`, `fixture`, `prompt`, `checks` (commands that decide success, including hidden checks the prompt does not
  mention, kept in `evals/hidden/<id>/` and copied in only for the check stage), and `max_minutes`.
- **Results:** `evals/results/<date>-<profile>.md` with one row per task and repeat: status, checks passed,
  duration, iterations, tokens, cost. Then totals: success rate, median time, median cost, p90 time. Commit results
  files. They are the history of model choices.
- `--repeat K` runs each task K times. Agents are not deterministic; a single run proves little.

## 6. Tests

Unit tests (no Docker, no model) must cover:

1. Contracts: valid and invalid examples, JSON round trip, `extra="forbid"`, limit merging.
2. Core: settings loading and defaults; redaction of keys and bearer-shaped values in logs and events; UUIDv7
   ordering.
3. Event mapping: recorded SDK event samples (capture real ones during development and save them under
   `packages/agent/tests/samples/`) map to the expected kinds and summaries; unknown events → `other`; the mapper
   never throws.
4. Runner with `FakeSandboxProvider` and `ScriptedAgentEngine`: the happy path produces `succeeded` and the
   expected event sequence with gapless `seq`; timeout → `timed_out` and the sandbox destroyed; cancel → `cancelled`
   and the sandbox destroyed; an exception in any step → `failed` and the sandbox destroyed; failing checks →
   `failed` / `checks_failed`; an empty diff → `no_changes`.
5. Local repo source: exclusions, size limit, outside-pointing symlinks skipped, baseline created with and without
   an existing `.git` (using a fake `SandboxFiles` that runs commands in a temporary directory).
6. Profile store: loading, validation errors, unknown profile.
7. Architecture: import-linter contracts pass (run in CI as `arch`).

Docker tests (`-m docker`):

8. Create a sandbox from the image, wait ready, check `/server_info`, execute `echo`, upload and read a file,
   destroy. Verify the port is bound to `127.0.0.1`, the container is gone after destroy, and labels are set.
9. Materialize a fixture repo and compute a diff after changing a file by command, without any model.

LLM test (`-m llm`, manual only): one small task on `node-api` succeeds end to end.

## 7. Work order

This is foundation work; one agent should do it in order. A second agent can take the parts marked (parallel)
once step 0 is merged.

1. Step 0 (§3) complete, CI green.
2. `contracts`, `core`.
3. `sandbox-image` and `sandbox` with docker tests. (parallel: `evals/` fixtures, tasks and hidden checks)
4. `repo`.
5. `agent`: start with `cf doctor`'s tool-call check against Vizhi, then the engine, then the mapping, with samples.
6. `runner`, sinks, artifacts.
7. `cli`.
8. Run `cf eval` for each profile with `--repeat 3` and commit the results.

## 8. Done means

- `check` (lint, typecheck, arch, unit tests) passes, and the docker tests pass locally and in CI.
- `cf doctor` passes every line on a developer machine with Docker and the Vizhi key.
- `cf run` on `node-api` with the §1 task succeeds and leaves no container behind. The same command interrupted with
  Ctrl-C also leaves no container behind.
- `cf eval --repeat 3` has run for at least two profiles, and the results files are committed.
- `README.md` explains setup (uv, Docker, beats access, `.env`), every command, and how to add a profile or a
  benchmark task. `sandbox-image/README.md` explains the image.
- The hand-off note covers:
  - deviations from this brief and why
  - anything unverified
  - the measured sandbox start-up time and CPU/memory use per task
  - the eval summary per profile, with **a recommendation for `MODEL_CODE`**, or a clear statement that no
    available model is good enough
  - problems found in the OpenHands SDK or agent-server, so they can be fixed in the beats fork
