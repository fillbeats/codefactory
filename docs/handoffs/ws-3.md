# WS-3 hand-off: Agent and runner

Owner of: `packages/agent/`, `packages/runner/`, `profiles/` (work plan §3).

## Status

| Milestone | State |
|---|---|
| **M5a** spike | done (findings below). Real-model check through Vizhi still open: needs model names and a token (§6 of the work plan) |
| **M5b** agent | done on `ws3-agent-runner`, stacked on WS-1's `ws1-m2-contracts-core` |
| **M5c** runner | done; uses WS-2's real `RepoSource`/`RepoBaseline` since M7 |
| **M7** end to end | **done** on `integrate-01` (WS-1 + WS-2 + WS-3 merged): `cf run` on an eval fixture with the real `DockerSandboxProvider`, `LocalRepoSource`, agent-server image and scripted model; docker test `test_runner_docker.py` covers it |
| **M8** eval runs | after M7; needs Vizhi |

## M5a findings (agent-server 1.73.1, SDK 1.73.1)

Measured on this Mac (Apple silicon, Docker Desktop, image already pulled) with a scripted OpenAI-compatible model.

| Question | Answer |
|---|---|
| Hardened container works? | Yes: `cap_drop=["ALL"]`, `no-new-privileges`, `pids_limit`, memory without swap, port published on `127.0.0.1` only. No capability had to be added back. |
| Start-up to `/ready` | 4.8–6.6 s |
| Version check | `GET /server_info` → `version` and `sdk_version` (both `1.73.1`) |
| Repo copy-in | `RemoteWorkspace.file_upload` of a tar.gz into `/workspace/project`, then `tar -x` with `execute_command`. `/workspace/project` is owned by `openhands`. |
| Model calls | Non-streaming chat completions. `LLM.extra_headers` reach the model server, so `X-Vizhi-Tags` works for cost tracking. The SDK also makes one call without tools at the start. |
| Model routing | Always route Vizhi models as `openai/<vizhi name>`: Vizhi names such as `huggingface/meta-llama/...` contain slashes that LiteLLM would otherwise treat as its own provider prefix. |
| **Cost and budget** | **LiteLLM has no prices for Vizhi model names, so cost reads 0 and `max_budget_usd` never triggers unless the LLM gets `input_cost_per_token` / `output_cost_per_token`.** With prices set, the server stops the run with `MaxBudgetReached`. → request R1. |
| Run limits | `run()` raises `ConversationRunError` whose `conversation_error.code` is `MaxBudgetReached` or `MaxIterationsReached`. |
| **Cancel** | **`pause()` waits for the current step: it took 53 s to stop a `sleep 60`. `interrupt()` stops at once and kills the running command.** `cancel()` uses `interrupt()`; a blocking `run()` then returns normally with status `paused`. |
| Secrets in events | The SDK masks the API key (`**********`) in event dumps. We still pass every raw record through `redact_record`. |
| Events seen | `ConversationStateUpdateEvent` (many; `full_state` snapshots are large), `SystemPromptEvent`, `MessageEvent` (user), `ActionEvent`, `ObservationEvent`, `ConversationErrorEvent`, `AgentErrorEvent`, `PauseEvent`, `InterruptEvent`. The agent's final message is the `finish` tool's `ActionEvent`, not a `MessageEvent`. |
| Image size | `ghcr.io/openhands/agent-server:1.73.1-python` is **5.66 GB**: it bundles VS Code, a browser, a Docker CLI and other agent CLIs (`INSTALL_CAPABILITIES`, `INSTALL_ACP_PROVIDERS` in beats' Dockerfile) that Code Factory does not use. → note N1 for WS-2. |

## M5b contents (`codefactory.agent`)

- `types.py`: `AgentEngine`, `AgentSession`, `AgentWorkspace`, `AgentEvent`, `AgentOutcome` (+ `OutcomeKind`), `CommandResult`,
  `OpenedAgent`. SDK-free; the runner depends only on these.
- `openhands_engine.py`: `OpenHandsEngine` (version check, profile → LLM → agent), `OpenHandsSession` (thread ↔ asyncio
  bridge, outcome classification, `interrupt()`-based cancel, `close()` that never hangs), `RemoteAgentWorkspace`.
- `mapping.py`: pure mapping of SDK event JSON to `TaskEvent` kinds, tested on events recorded from the real server
  (`tests/samples/`). Never raises; unknown events → `other`; full-state snapshots dropped from raw records.
- `llm.py`, `prompt.py` + `prompts/task.md` (brief §4.5), `toolcheck.py` (`check_tool_calling()` for `cf doctor`).
- `testing.py`: `ScriptedAgentEngine` / `Script` and `LocalAgentWorkspace` for runner tests without Docker or a model.
- Tests: 48 unit + 2 docker (`test_engine_docker.py`: the real engine against the real image with a scripted model:
  a full run, and cancel stopping a running command in under 10 s).

### Decisions and deviations

1. **`AgentSession.events()` yields `AgentEvent`, not `TaskEvent`.** `TaskEvent.seq` is assigned by the runner
   (brief §4.6), so the agent cannot build a valid `TaskEvent`. `AgentEvent` carries kind, summary, data, time and the
   redacted raw record; `kind=None` means "raw artifact only".
2. **`AgentEngine.open` returns `OpenedAgent(session, workspace)`** instead of a tuple, and the workspace type is the
   agent's own `AgentWorkspace` (upload, execute). WS-2's `SandboxFiles` should be satisfiable by it (request R2).
3. **Outcome is richer than finished/stopped/error:** `finished`, `budget_exceeded`, `max_iterations`, `cancelled`,
   `stuck`, `error`, so the runner can set `TaskStatus.budget_exceeded` without parsing text.
4. **The run uses the SDK's blocking `run()` on one dedicated thread** (its completion logic handles a WebSocket race
   we should not re-implement), with `timeout = max_wall_seconds + 300 s` as a backstop. The runner enforces the wall
   limit by calling `cancel()`.
5. `codefactory-agent` now depends on `httpx` directly (it was transitive), for the tool-call check.

## M5c contents (`codefactory.runner`)

- `runner.py`: `TaskRunner.run(spec, *, cancel=None, check_files=None, keep_sandbox=False) -> RunResult`. Stages as in
  brief §4.6. On every path (success, failure, limits, cancel, an exception, or the asyncio task itself being
  cancelled) it closes the session, saves `sandbox.log`, destroys the sandbox and (except for task cancellation)
  writes `result.json`. `seq` is gapless; a failing sink never fails the run.
- `ports.py`: the `SandboxProvider` / `RepoSource` shapes the runner relies on, exactly the brief's signatures, as
  structural protocols. WS-2's classes satisfy them without importing anything from the runner.
- `workspace_ops.py`: diff against the baseline (new, changed, deleted and binary files; capped at 5 MB),
  check-file staging (WS-2 R-1), checks with timeouts and full logs.
- `sinks.py` (`EventSink`, `ConsoleSink`, `JsonlSink`), `artifacts.py` (`ArtifactStore`, `LocalArtifactStore`:
  redacted writes, paths cannot escape the task directory), `profiles.py` (`ProfileStore`).
- `profiles/default.yaml` (model still `SET-ME…` until M8 picks one) and `profiles/mock.yaml` (scripted model, for
  trying the pipeline without Vizhi).
- `codefactory.agent.mock_model`: the scripted OpenAI-compatible server moved out of the tests into the agent package,
  so the runner tests, the mock profile and M7 can use it.
- Tests: 38 runner unit tests (every path above, with fakes and a real local git workspace) and
  `test_runner_docker.py`: **the runner end to end with the real engine and agent-server image and real git**
  (repo copy-in, agent run, diff, checks, artifacts, cleanup) in about 20 s, with a minimal test-only Docker provider.

### M5c decisions

6. **Checks run whenever the agent finished, even with no changes**, so `cf eval` can score `expect: explanation`
   tasks (WS-2 R-2). They are skipped after a timeout, cancel or limit; the diff is still collected so partial work
   is visible.
7. **"Collecting" is not a `TaskStatus`** (the contract has none); it is a `status` event with `data.stage`.
8. **Cancelling the runner's own asyncio task** (second Ctrl-C, worker shutdown) stops the agent first, cleans up
   within seconds, then re-raises `CancelledError`. No `result.json` in that case.
9. `check_files` is a `run()` argument today and is merged with `TaskSpec.check_files` once WS-1 adds it (R-1 from
   WS-2, which I support as proposed).
10. The task prompt now says the agent has no root and lists the available tools (WS-2 R-5).

## Integration update (after rebasing onto `ws1-m6-cli`, contracts 1.1.0)

- Branch rebased cleanly onto WS-1's `ws1-m6-cli` (M1, M2, contracts 1.1.0, M6).
- **Prices:** `codefactory.agent.llm` now reads `ModelRef.input_cost_per_mtok` / `output_cost_per_mtok` directly.
- **WS1-R1 (hidden checks) — done:** `TaskSpec.hidden_checks_dir` is read on the host (regular files only, symlinks
  skipped, 10 MB cap) and staged into `<workdir>/.cf-hidden/` after the diff and before the checks; it never appears
  in `diff.patch`. The `check_files` argument of `run()` stays as the general mechanism underneath.
- **WS1-R2 (composition) — done:** `codefactory.runner.build_task_runner(settings, *, console, keep_sandbox=False)` and
  `ProfileStore.list()`. It loads `codefactory.sandbox.DockerSandboxProvider` and `codefactory.repo.repo_source_for` by
  name (WS-2's names, checked against their work in progress) and raises `ConfigError("component_missing", …)` naming
  the missing one until WS-2's code is merged. `TaskRunner(keep_sandbox=...)` sets the default for `run()`.
- `make check`: everything passes except two WS-1 CLI tests that asserted the runner was missing (request R5).

## Integration (`integrate-01`, 2026-12-20)

WS-2 merged with no conflicts. Changes made while integrating, each with tests:

- Runner uses WS-2's `RepoSource`/`RepoBaseline`; keeps a narrower `SandboxProvider` view. `test_ports_conformance.py`.
- `build_task_runner` imports `DockerSandboxProvider` and `repo_source_for` directly (no name lookup).
- R5 closed: the two CLI tests simulate a missing component with `monkeypatch.delattr`.
- SDK banner and INFO logs no longer interleave with the console view (`LOG_LEVEL=DEBUG` restores them).
- `DockerSandboxProvider(extra_hosts=...)`: opt-in, off by default; the docker test maps `host.docker.internal`
  so it also runs on Linux CI. CI's docker job now also runs `smoke.sh` and `evals/verify.py` (WS-2 R-3).
- WS-2 R-6 closed: `redact_text` also redacts `name=value` / `name: value` secrets.
- Independent review findings, all fixed: an abandoned `create()` now removes its container from the worker thread
  (survives `asyncio.run` shutdown); missing images are never pulled; a failed start removes the "created"
  container; agent text is stripped of control characters before it reaches a terminal (`core.printable`);
  unreadable files and directories are `repo_unreadable` (no silent skip); absolute in-repo symlinks are made
  relative (no host path in the sandbox); `had_git` honours glob excludes; the runner removes the session key from
  `sandbox.log`; configuration from inside the repo is refused (D-12, contracts 1.2.0).

## Answers to other workstreams

- **WS-2 R-1 (check files):** agreed as proposed. The runner already stages them after collecting and before
  checking, outside the diff; it reads `TaskSpec.check_files` as soon as the field exists.
- **WS-2 R-5 (no root):** done, in `prompts/task.md`.

## Requests to other workstreams

- **R1 → WS-1 (contracts, additive):** add to `ModelRef`
  `input_cost_per_mtok: float | None = None` and `output_cost_per_mtok: float | None = None` (USD per million tokens).
  Without them the budget limit cannot work with Vizhi models (M5a). `codefactory.agent.llm.prices_per_token` already
  reads them with `getattr`, so nothing breaks before or after. Also for M6: `cf doctor` should warn when a profile has
  `max_budget_usd` set but no prices.
- **R2 → WS-2 (repo):** please make `SandboxFiles` structurally match `codefactory.agent.AgentWorkspace`
  (`workdir` property, `async upload(source: Path | bytes, destination: str)`,
  `async execute(command, *, cwd=None, timeout_s=600) -> result with exit_code, stdout, stderr, timed_out`). Then the
  runner passes the agent's workspace straight to `RepoSource.materialize` with no adapter. If you need a different
  shape, tell me and the runner will adapt.
- **N1 → WS-2 (image, note, not blocking):** the hardening flags above work as they are. The upstream image is 5.66 GB; a
  slimmer image built from beats with `INSTALL_CAPABILITIES` and `INSTALL_ACP_PROVIDERS` empty would cut start-up and
  pull time later (D-3 already plans building from the fork).
- **R3 → WS-1 (M6 `cf run` / `cf eval` wiring):** build the runner as `TaskRunner(sandboxes=DockerSandboxProvider(...),
  engine=OpenHandsEngine(allow_version_mismatch=settings.allow_version_mismatch), repo_sources=<LocalRepoSource
  factory from WS-2>, profiles=ProfileStore(settings.profiles_dir), sinks=[ConsoleSink(), JsonlSink(store)],
  artifacts=LocalArtifactStore(settings.artifacts_dir), settings=settings)`. Ctrl-C: first press sets the `cancel`
  event; second press cancels the task (the runner still destroys the sandbox). `cf doctor`'s tool check is
  `codefactory.agent.toolcheck.check_tool_calling(base_url=..., api_key=..., model=profile.model.model)`.
- **R5 → WS-1 (blocking `make check` once WS-3 is merged):** `apps/cli/tests/test_run.py::
  test_cli_reports_missing_components_as_config_errors` and `apps/cli/tests/test_admin_commands.py::
  test_missing_components_name_the_owner` assume `codefactory.runner.ProfileStore` / `build_task_runner` do not exist.
  With WS-3 merged they do, so both fail. Please make them simulate a missing component (e.g. monkeypatch
  `services._load`/`importlib.import_module` to raise `ImportError`) instead of relying on real absence.
- **R4 → WS-1 (optional):** add `types-PyYAML` to the root dev group; `runner/profiles.py` then needs no
  `pyright: ignore` comments.
- **N2 → WS-2 (sandbox, note):** the docker SDK's type stubs reject `ports={"8000/tcp": ("127.0.0.1", None)}`; `0` as
  the host port also lets Docker pick a free port and type-checks.

## Unverified

- Native tool calling through **Vizhi** with real models (`check_tool_calling()` is ready; needs model names + token).
- Behaviour on Linux hosts (CI): the docker test's scripted model listens on all interfaces there, because
  `host-gateway` is the bridge address on Linux.

## Open questions for the user

- Candidate coding models on Vizhi and a dedicated Code Factory token (work plan §6), so M5a's last check and M8 can run.
