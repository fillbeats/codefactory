# WS-2 hand-off: sandbox, repo and evals

Owner paths: `sandbox-image/` (except creating `VERSION`, which is WS-1's M1), `packages/sandbox/`, `packages/repo/`,
`evals/`. Branch `ws2-sandbox-repo-evals`, folder `codefactory-ws2`, currently rebased on `ws1-m2-contracts-core`.

## Status

| Milestone | State |
|---|---|
| **M3a** image + evals | **Done.** PR "WS-2 M3a: image and evals" once M1 and M2 are on `main`. |
| **M3b** sandbox | **Done**, on the branch. `make check` and `make test-docker` pass. |
| **M4** repo | **Done**, on the branch. `make check` and `make test-docker` pass. |

Verified on 2026-12-20 (Apple Silicon, Docker Desktop 29.9.3) on top of `ws1-m2-contracts-core`:
`make check` (176 unit tests, pyright strict, import-linter 3/3 kept), `make test-docker` (4 tests, real sandboxes),
`evals/verify.py` (benchmark OK), and no containers left behind. A pyright check confirmed that WS-3's
`AgentWorkspace` (branch `ws3-agent-runner`) is accepted as `SandboxFiles` with no adapter, and that
`DockerSandboxProvider` and `FakeSandboxProvider` both satisfy `SandboxProvider`.

## What is where

### M3a: `sandbox-image/` and `evals/`

- `sandbox-image/Dockerfile`, `build.sh`, `smoke.sh`, `README.md` (brief §4.1). Labels
  `codefactory.agent_server_version` and `codefactory.beats_commit` on the image.
- `evals/`: 3 fixtures, 9 tasks covering every kind in brief §5, hidden checks staged as `.cf-hidden/`
  (= `contracts.HIDDEN_CHECKS_DIRNAME`), reference solutions, `verify.py`, `README.md`, empty `results/`.

### M3b: `codefactory.sandbox`

| Name | What |
|---|---|
| `SandboxProvider` | Protocol: `create(spec, *, owner, task_id)`, `wait_ready(handle, *, timeout_s=120)`, `destroy(id)` (idempotent), `list(*, owner=None)`, `logs(id, *, tail=200)` |
| `SandboxInfo` | Frozen dataclass for `list`: `id, provider, status, image, owner, task_id, url, created_at, expires_at, labels`, `is_expired(now)` |
| `DockerSandboxProvider()` | The driver. No required arguments; connects to Docker on first use. Also `docker_version()` and `image_labels(image)` for `cf doctor`, and `close()` |
| `LABEL_*` | `codefactory.managed`, `.owner`, `.task_id`, `.created_at`, `.expires_at` |
| `codefactory.sandbox.testing` | `FakeSandboxProvider` (in-memory, records `created`/`destroyed`, `fail_create`/`fail_ready`); `AgentServerFiles` (files and commands over a real sandbox's REST API, for docker tests) |

Driver behaviour (brief §4.2): session key from `secrets.token_urlsafe(32)` passed only as `SESSION_API_KEY` in the
environment; `auto_remove`, CPU, memory = swap, pids, `nofile=65536`, `no-new-privileges`, `cap_drop=["ALL"]`;
port 8000 published as `("127.0.0.1", 0)` and read back from Docker; labels (ours override `spec.labels`);
`OH_ENABLE_VSCODE=false` by default (`spec.env` may override it, never `SESSION_API_KEY`). `wait_ready` polls
`/ready` with backoff, fails fast if the container stops, then requires `/server_info`; on failure it destroys the
container and puts the last 50 log lines (redacted, session key removed) in the error. `destroy` and `logs` only touch
containers labelled `codefactory.managed=true`. Every Docker failure leaves as `SandboxError`: `docker_unavailable`
(retryable), `image_not_found`, `sandbox_create_failed`, `sandbox_not_ready`, `sandbox_destroy_failed`,
`sandbox_not_found`, `sandbox_logs_failed`, `docker_error`.

Connecting: `DOCKER_HOST` if set (no fallback, so a wrong value is reported, not hidden); otherwise the default, then
the active Docker context's endpoint. The `docker_unavailable` message says what was tried and how to fix it.

### M4: `codefactory.repo`

| Name | What |
|---|---|
| `SandboxFiles` | Protocol: `workdir` property, `async upload(source: Path \| bytes, destination)`, `async execute(command, *, cwd=None, timeout_s=600) -> CommandOutcome` (WS-3 R2: same shape as `AgentWorkspace`) |
| `CommandOutcome` | Protocol: `exit_code`, `stdout`, `stderr`, `timed_out` |
| `RepoSource` | Protocol: `async materialize(target, *, workdir) -> RepoBaseline` |
| `RepoBaseline` | Frozen dataclass: `workdir`, `baseline_sha`, `had_git` |
| `LocalRepoSource(path, *, exclude=…, max_bytes=200 MB)` | The local source; `LocalRepoSource.from_spec(contracts.LocalRepoSource)` |
| `repo_source_for(spec)` | The `RepoSourceFactory` for the runner: `TaskSpec.repo` → `RepoSource` |
| `record_baseline(target, *, workdir, had_git)` | The baseline step on its own |

Behaviour (brief §4.3): refuses missing, non-directory and relative paths and anything over 200 MB after exclusions
(`repo_too_large`, checked before anything is uploaded); builds the tar.gz in a temporary file (always deleted);
includes `.git`; skips `exclude` names (glob patterns, at any depth) and symlinks that point outside the repository;
never follows directory symlinks; uploads to `/tmp/cf-repo-<id>.tar.gz`, extracts into the workdir, deletes the archive
even if extraction fails. Baseline: `git init` when there was no `.git` directory, then
`git add -A && git commit --allow-empty --no-verify -m "codefactory: baseline"`, SHA from `git rev-parse HEAD`.

## Decisions and deviations from the brief

1. **Hidden checks** live in `evals/hidden/<id>/` and are staged as `.cf-hidden/` (WS-1 added
   `TaskSpec.hidden_checks_dir`; WS-3's runner uploads it after the diff and before the checks).
2. **Task files** carry `kind`, `expect` (`changes` | `explanation`) and optional `notes` beyond the brief's fields.
3. **Seeded bugs ship with green visible tests**; the failing test is the hidden check (see `evals/README.md`).
4. **Reference solutions** and **`smoke.sh`** are additions.
5. **The baseline commit ignores the repository's own hooks and signing config** (`core.hooksPath=/dev/null`,
   `commit.gpgsign=false`) and uses a fixed identity. The brief's `--no-verify` alone still runs `post-commit` hooks
   and fails on `commit.gpgsign=true`.
6. **A `.git` *file*** (a worktree or submodule pointer to a path on the host) is not copied and counts as "no git":
   it would point nowhere inside the sandbox.
7. **`SandboxInfo` has more fields** than the CLI uses (`provider`, `image`, `url`, `created_at`, `labels`).
8. **Cancelling `create`** cannot stop the Docker call already in its thread. If the container still appears, the
   provider removes it in the background, and the CLI's label-based clean-up (second Ctrl-C) remains the backstop.
9. **`logs` on a missing sandbox raises `sandbox_not_found`** rather than returning "". The runner already catches
   errors from `logs`.

## Requests to other workstreams

- **R-1 (check files)**: resolved as `TaskSpec.hidden_checks_dir` (WS-1) and the runner's upload step (WS-3).
- **R-2 → WS-1 (`cf eval`): load and score tasks as in `evals/README.md`.** `TaskSpec.limits.max_wall_seconds =
  60 × max_minutes`; repo = `LocalRepoSource(path=evals/fixtures/<fixture>)`; `hidden_checks_dir =
  evals/hidden/<id>` when it exists. Scoring: `expect: changes` passes on `succeeded`; `expect: explanation` passes
  when the error code is `no_changes` and every check passed, with the agent's summary shown in the results file.
- **R-3 → WS-1 (CI, docker job):** `sandbox-image/build.sh && sandbox-image/smoke.sh`, then `make test-docker`, then
  `uv run --no-project --with pyyaml python evals/verify.py`.
- **R-4 → WS-1 (`cf doctor`):** "image version equals SDK version" can use `DockerSandboxProvider.image_labels()` and
  the `codefactory.agent_server_version` label.
- **R-5 (no root)**: done by WS-3.
- **R-6 → WS-1 (not blocking): `redact_text` does not catch `key=value` text.** It matches token shapes (bearer,
  `sk-…`, `ghp_…`, JWT) only, so a sandbox log line such as `SESSION_API_KEY=abc…` or `api_key=abc…` passes
  through. Proposal: also redact the value after `<name matching key|token|secret|password>=` or `: `. The sandbox
  driver already removes the session key itself from `wait_ready` errors.
- **To WS-3 (FYI):** use `repo_source_for` as the runner's `RepoSourceFactory`, and `DockerSandboxProvider()` as the
  provider. `FakeSandboxProvider` is in `codefactory.sandbox.testing` if the runner tests want it.

## Findings

- The agent-server boots in about 5 s with `cap_drop=["ALL"]` and `no-new-privileges`; no capability is added back.
- Idle sandbox: about 420 MB and 35 processes with VS Code on; about 350 MB and 5 with it off (the default now).
- `/server_info`, `/ready`, `/alive`, `/health` are public; `/api/*` needs `X-Session-API-Key`.
- The agent-server reports a command timeout as exit code -1.
- Correction to my earlier note: `docker.from_env()` does work on this Mac without `DOCKER_HOST`; docker SDK 7.1
  follows the active context. The explicit fallback stays as a safety net.
- The base image's `/server_info` build SHA is upstream's `v1.73.1` tag, not the beats commit: compare versions.

## Unverified

- The amd64 image build and the docker tests on GitHub's Linux runners (only run on arm64 macOS so far).
- How agents do on the benchmark: M8, with WS-3.

## Open questions for the user

- None.
