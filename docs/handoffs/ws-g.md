# WS-G hand-off: GitHub source and delivery (step 2)

Branch `ws-g-github`, folder `cf-g`, based on `bab344d` (contracts 1.3.0). Brief: `docs/briefs/02-steps-2-to-6.md` §3 WS-G.

## Status

Done. `make check` passes (ruff, pyright strict, import-linter 4/4 kept, 460 unit tests, 61 of them new). Docker tests
through `scripts/docker_lock.py`: `uv run pytest -m docker packages/repo packages/runner` → 3 passed (the new
`test_delivery_docker.py` plus the two existing ones), about 40 s, no containers left behind.

## What is where

| Name | File | What |
|---|---|---|
| `SuperfillBroker` | `packages/repo/src/codefactory/repo/broker.py` | `GitTokenProvider` over `POST {superfill_url}/api/internal/github/token`. httpx, 15 s, one client per call, `from_settings(settings)` |
| `GitHubRepoSource`, `RepoSources` | `repo/github.py` | Clone in the sandbox (D-16), baseline = cloned `HEAD`, `had_git=True`, `branch` = the base branch. `RepoSources(tokens, git_url=...)` is the `RepoSourceFactory` for local + GitHub |
| `commit_change`, `bundle_change`, `push_bundle`, `PushOutcome`, `default_branch`, `default_commit_message`, `AUTHOR_NAME/EMAIL` | `repo/delivery.py` | D-15 helpers |
| `GitHubApi` | `repo/github_api.py` | `create_pull_request(token, repository, head, base, title, body, draft) -> (number, html_url)`, incl. the 422 "already exists" lookup |
| `check_branch`, `remote_url`, `scrub`, `GIT` | `repo/gitutil.py` | Shared validation and the hardened git prefix (no hooks, signing, credential helpers, pager) |
| `SandboxFiles.download`, `RepoBaseline.branch` | `repo/base.py` | `download(path) -> bytes`; `branch: str \| None = None` (additive) |
| `download` | `agent/types.py`, `openhands_engine.py` (`RemoteAgentWorkspace`, SDK `file_download` into a private temp file, always removed), `testing.py` (`LocalAgentWorkspace`) | |
| Delivery stage, `first_seq` | `runner/runner.py` | see below |
| `ArtifactStore.write_bytes` / `read_bytes` | `runner/artifacts.py` | binary, not redacted; `LocalArtifactStore` writes 0600 |
| `default_repo_sources(settings)` | `runner/composition.py` | `RepoSources(SuperfillBroker)` when `CF_SUPERFILL_URL` and `CF_INTERNAL_SERVICE_TOKEN` are set, else `repo_source_for` (kept, local only) |
| Tests | `repo/tests/test_broker.py`, `test_github_api.py`, `test_github_source.py`, `test_delivery.py`, `server_files.py`; `agent/tests/test_workspace_download.py`; `runner/tests/test_delivery_stage.py`, `test_delivery_docker.py` | |

### Runner delivery stage

When `spec.delivery.mode != "none"`, the agent finished, was not cancelled and the diff has files: right after
`collect_diff` the runner emits `status {"stage": "committing"}` and commits the staged index on the branch
(`delivery.branch` or `codefactory/<slug 30>-<task id first 8>`; refused if equal to the base branch). After the checks,
if the run's verdict is `succeeded`, it bundles `base_sha..refs/heads/<branch>` into the artifact `delivery.bundle`,
emits `status {"stage": "committed", branch, commit}`, and sets `RunResult.delivery = DeliveryResult(pushed=False)`.
`RunResult.delivery` is only set on a succeeded run. A bundle error fails the run (`RepoError`). `run(...,
first_seq=1)` sets the first event's `seq`.

### Security properties (each covered by a test)

- Clone token: `mkdir -m 700 /tmp/cf-git-<id>` (umask 077), token uploaded as a file (chmod 600), askpass script
  reads it; `GIT_ASKPASS`, `GIT_TERMINAL_PROMPT=0`, `credential.helper=` empty. The directory is removed in a
  `finally`; if removal fails the run stops (`clone_secret_cleanup_failed`) so the agent never starts next to a token.
  The token is in no command line, in no remote URL, in no error (scrubbed). The docker test checks inside the
  sandbox, after the agent ran, that no `/tmp/cf-git-*` exists and that `origin` has no credentials.
- Commit in the sandbox: fixed author/committer via `GIT_AUTHOR_*`/`GIT_COMMITTER_*`, `--no-verify`,
  `core.hooksPath=/dev/null`, `commit.gpgsign=false`; a soft reset to `base_sha` first, so the result is exactly one
  commit on top of the base even if the agent committed; `.cf-hidden/` reset to its base state (never committed).
- Push on the host: temporary **bare** repo (no checkout, so no hook, filter or attribute runs), environment-only
  config (`GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_GLOBAL=/dev/null`, `HOME`=temp dir, `GIT_ASKPASS=/bin/false`), token as
  `http.<remote URL>.extraHeader` (Basic `x-access-token:<token>`) via `GIT_CONFIG_COUNT/KEY/VALUE` only,
  `fetch/transfer.fsckObjects`, `http.followRedirects=false`, `protocol.ext.allow=never`. Never `--force` or `+refspec`.
  Existing remote branch with another commit → `branch_exists`; with the same commit → success, `already_there=True`
  (retries are idempotent). Bundle must descend from `base_sha` and hold a change. Temp dir always removed.
- Names: branches through `contracts.BranchName` plus git's per-component rules (`.x`, `x.lock`, `HEAD`); repository
  through `REPOSITORY_PATTERN`; git URLs must be https/http/git/ssh/file or an absolute path, without credentials.

## Decisions and deviations

1. **`push_bundle` returns `PushOutcome(commit_sha, already_there)`** instead of `None`, so the worker can tell a retry
   from a first push. `token` is `SecretStr | None` (None only for unauthenticated remotes: tests, mirrors).
2. **`commit_change` has an extra optional `base_sha`** (soft reset first, see above). The runner always passes it.
3. **`require_checks_pass=False` makes failed checks non-fatal** for delivery tasks (status `succeeded`, failed checks
   listed). Without delivery, failed checks still fail the run as before. Otherwise the flag could never have an effect.
4. **Commit happens before the checks, bundle after** (brief: commit right after the diff; deliver only on success).
   A failed run therefore still shows the `committing` event but has no bundle and no `delivery`.
5. **`RepoBaseline.branch`** (additive, default None) carries the base branch out of `GitHubRepoSource`.
6. **`ArtifactStore` gained `write_bytes`/`read_bytes`**: the bundle is binary and must not be redacted.
7. **Broker error mapping** (from Superfill's route in the `superfill-cf` worktree, read only): 401/404 →
   `github_not_configured`; 403 `not_connected`, 409 `needs_reauth`/`suspended` → `not_connected`; 403
   `repo_not_installed` → `repo_not_installed`; other 403 → `repo_forbidden`; 409 `not_configured` →
   `github_not_configured`; 5xx, 429, transport errors, malformed 200 → `broker_unavailable` (retryable); other 4xx →
   `broker_rejected` (a code not in the protocol docstring).
8. **`GitHubApi` errors**: `github_unauthorized`, `repo_forbidden`, `github_rate_limited` (retryable),
   `repo_not_found`, `pr_rejected` (422 with GitHub's message), `github_unavailable` (retryable), `pr_failed`.
9. **`LocalAgentWorkspace.download`** maps `/workspace/...` like `upload`, and reads other paths where commands wrote
   them (commands are only rewritten for `/workspace`), so `bundle_change`'s `/tmp` file works in unit tests.
10. `ServerFiles` (`repo/tests/server_files.py`) subclasses `codefactory.sandbox.testing.AgentServerFiles` to add
    `download`, because `SandboxFiles` now requires it and the sandbox package is not mine (request R-1).

## Requests

- **R-1 → sandbox owner:** add `download(path) -> bytes` (`GET /api/file/download?path=`) to
  `codefactory.sandbox.testing.AgentServerFiles`; then delete `packages/repo/tests/server_files.py`.
- **R-2 → lead (worker, deliver job):** `token = await broker.repo_token(..., access="push")`; write
  `artifacts.read_bytes(task_id, delivery.bundle_artifact)` to a temp file (or use the local path); `await
  push_bundle(path, repository=..., base_sha=d.base_sha, branch=d.branch, token=token.token,
  git_url=settings.github_git_url)`; for `pull_request` mode `GitHubApi(base_url=settings.github_api_url)
  .create_pull_request(token.token, repo, d.branch, d.base_branch, title, body, draft)`; store
  `DeliveryResult(pushed=True, pr_url, pr_number)`. Title: `delivery.pr_title` or the task title.
- **R-3 → Superfill (WS-U / lead):** the broker route ignores `access`; every token Superfill issues has the App's full
  permissions on the repository (including push). Narrow pull tokens to `contents: read` when `access == "pull"`, so
  the clone token in the sandbox cannot push even during its few seconds there. Also note its zod schema requires
  UUIDs for `userId`/`connectionId`, stricter than `GitHubRepoSource` (any 1–100 chars).
- **R-4 → lead (docs):** ARCHITECTURE §4/§7 could mention the `committing`/`committed` stages, the bundle artifact and
  the push environment above; DECISIONS needs nothing new unless deviation 3 should be recorded.
- **R-5 → WS-P (FYI):** `runner.py` changes are limited to: imports, `_RunState` (3 fields), `_Emitter(first_seq)`,
  `run(first_seq=...)`, the commit/bundle block in `_execute`, `_commit`, `_verdict` (`checks_must_pass`) and
  `_result(delivery=...)`. `runner/ports.py` is untouched.

## Unverified

- Against real GitHub: the https clone with askpass, the `extraHeader` push, fetching `base_sha` by id (GitHub allows
  it; tested only on local and `git daemon` remotes), and `create_pull_request` (tested with MockTransport only).
- Pushing from a shallow (depth 1) temporary repo to GitHub when `base_sha` is no longer a branch tip: works with local
  remotes; GitHub accepts pushes from shallow clones in general.
- Linux CI: the docker test binds the git daemon to 0.0.0.0 there (like the scripted model); only run on macOS Docker
  Desktop, where `host.docker.internal` reaches a 127.0.0.1-bound daemon (verified).
- Renamed repositories: `http.followRedirects=false` makes pushes to a renamed repo fail instead of following.
