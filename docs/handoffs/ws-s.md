# Handoff WS-S: store, queue and API (step 3, tool surface for step 4)

Branch `ws-s-api`, worktree `cf-s`. Brief: `docs/briefs/02-steps-2-to-6.md` §3 WS-S. Touched only `packages/store/**`,
`apps/api/**`, `uv.lock` (httpx dev group) and this file.

## What is where

| Path | What |
|---|---|
| `packages/store/src/codefactory/store/memory.py` | `MemoryTaskStore(clock=)`: everything under one `asyncio.Lock`, same rules as Postgres |
| `packages/store/src/codefactory/store/postgres.py` | `PostgresTaskStore(engine, clock=)` / `PostgresTaskStore.connect(url)`: SQLAlchemy 2 Core async + asyncpg; `async_database_url()` |
| `packages/store/src/codefactory/store/schema.py` | Tables `tasks`, `task_events`, `jobs`, `workspace_secrets` |
| `packages/store/src/codefactory/store/common.py` | Rules both stores share (`CANCEL_AT_ONCE`, `CANCELLED_BY_USER`), `TaskCounts` protocol (extra, see Requests) |
| `packages/store/src/codefactory/store/migrate.py` + `migrations/` | Alembic without an ini file; `0001_initial` |
| `packages/store/tests/conftest.py` | `store` fixture: memory, plus Postgres under `-m docker` (throwaway container) |
| `packages/store/tests/test_contract.py` | The shared `TaskStore` contract suite (34 tests, run against both stores) |
| `packages/store/tests/test_postgres.py` | Postgres only: concurrent claims, fairness under concurrency, concurrent approve/create, schema == migrations, downgrade/upgrade + CLI |
| `apps/api/src/codefactory/api/app.py` | `create_app(settings, store, *, clock=None, stream=None)` |
| `apps/api/src/codefactory/api/signing.py` | HMAC sign/verify, `/v1` message format, `USER_HEADER` |
| `apps/api/src/codefactory/api/tools.py` | `POST /tools/{tool_name}` and the five tools |
| `apps/api/src/codefactory/api/cards.py` | `TaskRecord` → task card, list card, model summary, `data` |
| `apps/api/src/codefactory/api/v1.py` | `GET /v1/tasks`, `/v1/tasks/{id}`, `/v1/tasks/{id}/events?after=`, `/v1/tasks/{id}/stream` (SSE) |
| `apps/api/src/codefactory/api/ops.py` | `/healthz`, `/readyz`, `/metrics` |
| `apps/api/src/codefactory/api/__main__.py` | `python -m codefactory.api` (uvicorn) |
| `apps/api/tests/` | signing, every tool, card mapping, ownership, idempotency, Superfill's refresh contract, `/v1`, SSE resume, ops |

## How to run

```bash
# migrations (URL from CF_DATABASE_URL, or --url; postgresql:// and postgres:// are accepted too)
uv run python -m codefactory.store.migrate                     # upgrade head
uv run python -m codefactory.store.migrate upgrade head --sql  # print SQL only
uv run python -m codefactory.store.migrate current
uv run python -m codefactory.store.migrate downgrade base      # development only

# API (needs CF_SUPERFILL_SECRET; CF_DATABASE_URL unless --memory)
uv run python -m codefactory.api --host 0.0.0.0 --port 8780
CF_SUPERFILL_SECRET=dev-only uv run python -m codefactory.api --memory   # dev: tasks vanish, no worker sees them

# tests
make check
uv run python scripts/docker_lock.py uv run pytest -m docker packages/store
```

Results at hand-off: `make check` green (499 passed, 47 deselected; ruff, pyright strict 0 errors, import-linter 4/4
kept). Postgres suite through the lock: 40 passed (34 contract + 6 Postgres-only) in about 4 s; the container
(`postgres:16-alpine`, label `codefactory.test=store`, `127.0.0.1::5432`, trust auth, no password) is removed after.

## Behaviour and decisions

**Store**
- Times come from the store's `Clock`, not Postgres `now()`, so both stores behave identically under the shared tests
  (FakeClock). Hosts need NTP; leases are tens of seconds.
- `claim_job`: oldest first (`created_at`, then id) among unclaimed jobs with `available_at <= now`;
  `FOR UPDATE SKIP LOCKED OF jobs`. A `run` job is skipped when its owner has `>= per_user_running` tasks that are in
  `RUNNING_STATUSES` **or whose job a worker currently holds** (closes the gap between claim and the worker's first
  status update). `deliver` jobs ignore the limit (the task is already `pushing`, which itself counts). Fairness under
  concurrency: after locking a run candidate, the claim takes `pg_advisory_xact_lock(hashtextextended(owner, 0))` and
  recounts; a lost race skips to the next candidate (max 10). Tested with 8 concurrent claims for one user.
- `renew_lease` fails once the lease has expired (expired = lost), not only when another worker holds the job.
- `release_job`/`requeue_job` clear the holder and set `available_at = now + retry_in_s`; `attempts` counts claims.
- `pending_jobs` counts all unclaimed jobs, including ones delayed by `retry_in_s`.
- `expired_jobs` only lists; it does not mark. Two reapers could see the same job; the worker should act through
  `requeue_job`/`drop_job` + `update_task`, which are idempotent.
- `request_cancel` on `queued`/`awaiting_approval` sets `cancelled`, `finished_at` and `error = cancelled / "The task
  was cancelled."`, and deletes the task's **unclaimed** jobs. A held job is left alone (see Requests: worker must
  re-read the task after claiming).
- `update_task` does not guard transitions (e.g. terminal → running is allowed); `updated_at` changes on every update.
- `append_events` raises `KeyError` for an unknown task and `ValueError` for events of another task; stores data as
  JSONB; `last_event_seq = GREATEST(old, max(batch))`. Unknown event kinds read back as `other`.
- `create_task` with a reused `spec.id` (different call) raises `ValueError`. Concurrent retries of one call create one
  task (`ON CONFLICT (owner, call_id) DO NOTHING` + re-select).

**API**
- `POST /tools/{name}`: 413 over 256 KiB → 401 bad signature → 404 unknown tool → 200 `ToolFailure`
  (`invalid_request`, `invalid_input` naming fields, never values) → tool. Signature compared exactly
  (`sha256=<lowercase hex>`, constant time, ±300 s). Unexpected exceptions are a 500 (Superfill shows
  `plugin_unavailable`); `CodeFactoryError` becomes a `ToolFailure` with its code.
- Responses are dumped with `exclude_none` (Superfill's card fields are optional, not nullable; `data` keeps nulls).
- **WS-U contract (covered by tests):** `create_task`, `get_task`, `approve_task`, `cancel_task` always return
  `data.task_id` and a `task` card on success. Only `create_task` deduplicates on `(owner, callId)`; the other tools
  never look at `callId` (tests reuse and vary call ids across refreshes).
- `approve_task`: `awaiting_approval` → approve; `pushing`/`succeeded` → success (retry-safe); other terminal →
  `task_finished`; still running → `not_ready`. `cancel_task`: `cancelled` → success (retry-safe); other terminal →
  `task_finished`; else `request_cancel` (running tasks show "Cancelling…").
- Failure codes used: `github_not_connected`, `task_not_found` (also for other users' tasks), `not_ready`,
  `task_finished`, `invalid_input`, `invalid_request`.
- Cards: text passes `printable()` and is clipped to Superfill's limits; links only when absolute https (PR URL, else
  `{github_git_url}/{repo}/tree/{branch}` once pushed); list ≤ 20 items. Title = first non-empty line of the task,
  ≤ 80 chars. Awaiting approval detail: "Ready: N files changed, checks passed. Say 'approve' to push." (variants for
  "1 file", "some checks failed", "no checks configured").
- `/v1` signature (deviation, see below): `HMAC(secret, "<ts>.<METHOD> <raw path>[?<raw query>]\n<user id>")` with
  `X-Superfill-Timestamp`, `X-Superfill-Signature`, `X-Superfill-User`. Other users' tasks → 404.
- SSE: `id: <seq>`, default event type with the `TaskEvent` JSON; resume via `Last-Event-ID` or `?after=`; polls the
  store (1 s), `: keepalive` after 15 s idle, `event: end` with `{"status", "last_event_seq"}` when terminal (one final
  read after seeing the terminal status), ends after 1 h so clients reconnect.
- `/metrics`: `codefactory_jobs_pending` and `codefactory_tasks{status=...}` for every status. `/readyz` = a
  `pending_jobs()` call within 5 s. `/healthz`, `/readyz`, `/metrics` are unauthenticated (private network).
- FastAPI docs UI is off (`/docs`, `/redoc`); `/openapi.json` stays.
- `v1.py` has no `from __future__ import annotations` on purpose (FastAPI must resolve a closure dependency).

## Deviations from the brief

1. **`/v1` signs the user id too.** The brief's wording signs `"<timestamp>.<method> <path>"` with the user only in a
   header; then a captured signature could be replayed for any user for 5 minutes. The signed message adds
   `"\n<user id>"` and includes the raw query string. Nothing calls `/v1` yet (WS-U polls `get_task`), so nothing
   breaks.
2. `TaskCounts.count_tasks_by_status()` is an extra method on both stores, used by `/metrics` through an `isinstance`
   check, because `TaskStore` has no count method and must not change shape.
3. `create_app` raises `ConfigError("superfill_secret_missing")` without a secret instead of serving unauthenticated.
4. `httpx` added as an `apps/api` dev dependency group (tests); it was already in the environment transitively.

## Requests to the lead

1. Add `count_tasks_by_status()` to the `TaskStore` protocol (both stores already implement it), then drop
   `TaskCounts`.
2. Put `USER_HEADER = "X-Superfill-User"` and the `/v1` message format into `contracts.tools` (and the Superfill side,
   when it calls `/v1`) if you accept deviation 1; or tell me to revert to the brief's literal format.
3. Worker: after `claim_job`, re-read the task and complete/drop the job if the task is terminal or
   `cancel_requested` (a cancel can land between claim and the first status update; the store does not guard
   transitions). Use `expired_jobs` → `requeue_job` (retry) or `update_task(failed)` + `drop_job`.
4. Docs I did not touch (lead-owned): README/ARCHITECTURE could mention `python -m codefactory.store.migrate`,
   `python -m codefactory.api`, the `/v1` signature, and that times come from process clocks.
5. Consider adding `CF_API_BIND`/port settings and a `deploy/` migrations job (WS-K) running
   `python -m codefactory.store.migrate`.

## Not verified

- The API against Postgres end to end (the store is verified on Postgres; the API tests use the memory store), and
  the API under real uvicorn beyond a smoke run (`--memory`: `/healthz`, `/readyz`, 401 on an unsigned tool call,
  `/metrics`).
- A real call from Superfill's `remote.ts` (the signing test reproduces its HMAC format; no cross-process test).
- SSE through a proxy/load balancer and real `EventSource` reconnect behaviour; httpx's ASGI transport was used.
- Performance of the claim query at large job counts (indexes exist on `jobs(worker_id, created_at)` and
  `tasks(owner, created_at)`; not load-tested).
