# WS-2 hand-off: sandbox, repo and evals

Owner paths: `sandbox-image/` (except creating `VERSION`, which is WS-1's M1), `packages/sandbox/`, `packages/repo/`,
`evals/`. Branch `ws2-sandbox-repo-evals`, folder `codefactory-ws2`.

## Status

| Milestone | State |
|---|---|
| **M3a** image + evals | **Done**, on the branch. Verified locally (below). Waiting for M1 so it can go to `main` with CI. |
| M3b sandbox | Not started: needs M2 (`contracts`, `core`) merged. |
| M4 repo | Not started: needs M2 merged. |

### M3a: what was built

- `sandbox-image/Dockerfile`: brief §4.1, based on `ghcr.io/openhands/agent-server:${AGENT_SERVER_VERSION}-python`
  (base image is a build argument). Adds ripgrep, unzip, build-essential, jq, curl, pnpm and yarn through corepack,
  system git defaults, and labels `codefactory.agent_server_version` and `codefactory.beats_commit`. Entrypoint and
  user unchanged.
- `sandbox-image/build.sh`: reads `VERSION` without sourcing it, validates both values, tags
  `codefactory-sandbox:<version>-<8-char commit>` and `:local`.
- `sandbox-image/smoke.sh` (addition): checks tools, git defaults, labels and user, then boots the agent-server under
  the brief §4.2 hardening and waits for `/ready`.
- `sandbox-image/README.md`.
- `evals/`: 3 fixtures, 9 tasks covering every kind in brief §5, hidden checks for the 8 tasks that change code,
  reference solutions, `verify.py`, `README.md`, an empty `results/`.

### How it was verified (2026-12-20, Apple Silicon, Docker Desktop 29.9.3)

- `build.sh` built `codefactory-sandbox:1.73.1-e677905b` from WS-1's `VERSION` (`VERSION_FILE=…/codefactory-ws1/sandbox-image/VERSION`).
- `smoke.sh`: all checks pass.
- `uv run --no-project --with pyyaml python evals/verify.py`: "benchmark OK". For each of the 8 change tasks, the
  fixture's own tests pass, at least one check fails before any change, and every check passes with the reference
  solution. The ambiguous task passes all checks with no change. Everything ran in the image with `--network none`.
- `verify.py` passes ruff check and format with WS-1's root configuration.

## Decisions and deviations from the brief

1. **Hidden checks are staged as `.cf-hidden/` in the workdir**, after diff collection and before the checks. Checks
   refer to them by that path (`node --test ".cf-hidden/*.test.js"`, `python -m unittest discover -s .cf-hidden`).
   The brief says "copied in only for the check stage" but does not say where or by whom; see request R-1.
2. **Task files carry two fields beyond the brief's list:** `kind` (to prove coverage) and `expect` (`changes` or
   `explanation`), plus optional `notes`. `expect` exists because the right outcome of the ambiguous task is no
   change, which the runner reports as `failed`/`no_changes`; the eval harness must score it differently (R-2).
3. **Seeded bugs ship with green visible tests.** The brief says "a seeded bug with a failing test". Here the failing
   test is the hidden check, and the visible suite only covers the case that works (like a real untested bug). A
   fixture with a red suite would make every other task on it start red.
4. **Reference solutions** (`evals/solutions/*.patch`) are an addition. They prove each task is solvable and that
   its hidden checks agree with its prompt. The agent never sees them: only the fixture directory is copied in.
5. **`smoke.sh`** is an addition, so CI can check a built image without Python (R-3).
6. pnpm 12.30.1 and yarn 1.22.22 (latest on npm today) are pinned as build arguments in the Dockerfile.

## Requests to other workstreams

- **R-1 → WS-1 and WS-3: a way to add files for the check stage.** `TaskSpec` has no field for it, and the runner
  goes straight from collecting to checking. Proposal, additive: `TaskSpec.check_files: dict[str, str] = {}`
  (path relative to the workdir → text content). The runner uploads them after `collecting` and before `checking`,
  and they are not part of the diff. `cf eval` fills it from `evals/hidden/<id>/`, prefixing each path with
  `.cf-hidden/`. (Without it, `cf eval` could prepend a check that writes the files from base64, but every check
  result and log would then carry the file contents.)
- **R-2 → WS-1 (`cf eval`): load and score tasks as in `evals/README.md`.** Read `evals/tasks/*.yaml` (fields
  above); `TaskSpec.limits.max_wall_seconds = 60 × max_minutes`; repo = `LocalRepoSource(path=evals/fixtures/<fixture>)`.
  Scoring: `expect: changes` passes on `succeeded`; `expect: explanation` passes when the error code is `no_changes`
  and every check passed, with the agent's summary shown in the results file for a person to judge.
- **R-3 → WS-1 (CI, docker job):** after the docker tests, run `sandbox-image/build.sh && sandbox-image/smoke.sh`,
  then `uv run --no-project --with pyyaml python evals/verify.py`. Together they take a few minutes after the base
  image pull (5.7 GB).
- **R-4 → WS-1 (`cf doctor`):** "image version equals SDK version" can read the image label
  `codefactory.agent_server_version` (`docker image inspect`), with no container start.
- **R-5 → WS-3 (FYI for the prompt and profiles):** inside the sandbox the agent has no root (`sudo` is blocked by
  `no-new-privileges`), so it cannot `apt-get install`. Node 24, Python 3.13, npm, pnpm, yarn, git, rg, jq and gcc are
  there.

## Findings for M3b (sandbox driver)

- The agent-server boots in about 5 s with `cap_drop=["ALL"]` and `no-new-privileges`; **no capability needs adding
  back**.
- Idle sandbox: about 420 MB and 35 processes; with `OH_ENABLE_VSCODE=false`, about 350 MB and 5. Plan: the driver
  defaults it to `false`.
- `/server_info`, `/ready`, `/alive`, `/health` are public; `/api/*` needs `X-Session-API-Key` (401 without it).
  `wait_ready` can poll `/ready` without the key.
- **macOS: `/var/run/docker.sock` does not exist** with Docker Desktop. The socket is
  `~/.docker/run/docker.sock` (context `desktop-linux`), so `docker.from_env()` fails unless `DOCKER_HOST` is set. The
  driver should honour `DOCKER_HOST` and otherwise resolve the current Docker context's endpoint, and give the
  `docker_unavailable` error a hint about it.
- The base image's `/server_info` reports upstream's build (`OPENHANDS_BUILD_GIT_SHA` is upstream's `v1.73.1` tag,
  not the beats commit). The version check must compare versions, not commits.

## Unverified

- The amd64 build. The base image exists for amd64; the build is expected to work the same on GitHub's runners but
  has only been run on arm64.
- How agents actually do on the tasks: that is M8, with WS-3.

## Open questions for the user

- None blocking. R-1 needs a decision from WS-1 (contract) and WS-3 (runner).
