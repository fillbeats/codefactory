# WS-P hand-off: safety (step 5)

Branch `ws-p-safety`, folder `cf-p`, on top of `bab344d` (contracts 1.3.0, brief 02).

## Status

Done: model proxy, agent/runner side, Docker network allow-list, tests. Verified on 2026-12-20 (Apple Silicon,
Docker Desktop): `make check` passes (lint, pyright strict, import-linter 4/4 kept, 494 unit tests), and
`uv run python scripts/docker_lock.py make test-docker` passes: **9 docker tests**, including the 2 new ones. No
containers or networks left behind.

## What is where

### `codefactory.modelproxy` (new code in the skeleton package)

| Name | What |
|---|---|
| `ModelGrants` (`grants.py`) | In-memory grant table. `grant(task_id, owner, model: ModelRef, budget_usd) -> Grant`, `revoke(task_id)` (idempotent, returns the final `GrantState`), `revoke_all()`, `authenticate(token)`. Token = `sk-cf-` + `secrets.token_urlsafe(32)` (so `core.redact_text` already catches it). Lookup by SHA-256, confirmed with `hmac.compare_digest`. Granting again for a task revokes its old token. |
| `Grant` | `task_id, model, base_url, api_key: SecretStr`; structurally an `agent.ModelEndpoint`. |
| `Upstream`, `upstream_from_env` (`upstream.py`) | The real endpoint and key, read from the profile's `CF_*` variables (`ModelRef.base_url_env` / `api_key_env`, D-12) at grant time, on the worker host only. Injectable (`upstream_for=`). |
| `ModelProxyApp` (`app.py`) | Starlette app: `POST /v1/chat/completions` (streaming and not), `GET /v1/models` (upstream list filtered to the granted model), `GET /healthz`. |
| `ModelProxyServer`, `ModelProxy` (`server.py`) | uvicorn on an asyncio task in the current loop, without uvicorn's signal handlers (the worker / `cf run` keeps Ctrl-C). `ModelProxy` = grants + app + server and satisfies the runner's `ModelAccess`: `grant` starts the server on first use, `revoke` stops it when the last grant ends, unless it was started explicitly (`start()` / `async with`), as a long-running worker should. `ModelProxy.from_settings(settings)` uses `model_proxy_bind` and `model_proxy_url`. |

Proxy rules, in order: bad/unknown/revoked token → 401; body over `max_request_bytes` (default 8 MiB) → 413; not a
JSON object → 400; `model` ≠ granted model → 403 `model_not_allowed`; spend ≥ budget → 402 `budget_exceeded`
(OpenAI clients do not retry 402). Forwarded headers are chosen by the proxy (real key, content type, accept,
`Accept-Encoding: identity`, `X-Vizhi-Tags`); nothing else from the sandbox passes. `X-Vizhi-Tags` =
`codefactory,task-<id>,owner-<owner>` + harmless client tags (`profile-…`); client `task-`/`owner-` tags are dropped.
Streaming: SSE bytes pass through unchanged; the proxy sets `stream_options.include_usage=true` and charges the final
usage chunk. Cost = usage × the profile's per-million prices. No usage reported → an estimate (4 bytes per token).
Revoking mid-stream cuts the stream. Upstream errors pass through with their status and are not charged; transport
errors → 502. Logs carry task id, model, status, token counts and cost only (a test checks that keys, tokens and
prompts never appear).

### Agent and runner

- `agent/types.py`: `ModelEndpoint` protocol (`base_url`, `api_key`); `AgentEngine.open(..., model_endpoint=None)`.
- `agent/llm.py`: `build_llm(..., endpoint=None)`; the endpoint replaces `base_url`/`api_key` (now optional).
- `agent/openhands_engine.py`: only the LLM part of `open()` — with an endpoint the profile's key is never read.
- `agent/testing.py`: `ScriptedAgentEngine.open` accepts `model_endpoint` and records it (`model_endpoints`).
- `runner/ports.py`: `ModelAccess` protocol (`grant(*, task_id, owner, model, budget_usd) -> ModelEndpoint`,
  `revoke(task_id)`); exported from `codefactory.runner`.
- `runner/runner.py`: `TaskRunner(model_access=None)`; grants right before `engine.open` (budget =
  `limits.max_budget_usd` after task overrides), revokes in `_cleanup` on every path (also failed grant, open error,
  cancel event, asyncio cancellation); a failing revoke is logged, never fails the run. Plus one line: the
  `SandboxSpec` gets `network=sandbox_network_policy(settings)`.
- `runner/safety.py`: `sandbox_network_policy(settings)` → `open`, or `allowlist` with `network_allowlist` plus the
  model proxy's host when `model_proxy` is on.
- `runner/composition.py`: `build_task_runner(..., model_access=None)`; with `settings.model_proxy` and no
  `model_access`, a `ModelProxy.from_settings(settings)`, and the default `DockerSandboxProvider` then gets
  `host.docker.internal: host-gateway` (needed on Linux) when the proxy URL uses that name.
- `runner/pyproject.toml`: depends on `codefactory-modelproxy` (allowed by the layers contract).

### Network allow-list (`codefactory.sandbox.network`, `sandbox-image/egress-proxy/`)

- `EgressManager`: creates the internal network `codefactory-sandboxes` (`internal: true`) and one egress proxy per
  distinct allow-list (`codefactory-egress-<sha256[:12]>`), on the default bridge and connected to the internal network
  under its own name as alias. The proxy is unprivileged, read-only, `cap_drop ALL`, 64 MB, 64 pids, `restart:
  unless-stopped`, gets `host.docker.internal: host-gateway` (model proxy on the host) and publishes nothing. It
  waits until the proxy logs that it listens. Proxies stay up between tasks; `teardown()` removes what its labels
  select. Labels: `codefactory.component=egress-proxy|sandbox-network`.
- Helpers: `validate_allowlist` (host names, `*.domain`, IP literals), `host_allowed`, `proxy_env`, `network_url`.
- `docker_provider.py` (network part only): in allowlist mode the sandbox joins only the internal network, publishes
  no port, gets `HTTP(S)_PROXY`/`http(s)_proxy`/`NO_PROXY` (localhost only; `SandboxSpec.env` cannot override them),
  no `extra_hosts`, and its URL is `http://<ip on codefactory-sandboxes>:8000` (also in `list()`).
  `DockerSandboxProvider(egress=EgressManager(...))`. Open mode is unchanged.
- `sandbox-image/egress-proxy/`: `proxy.py` (standard-library asyncio proxy: CONNECT tunnels and absolute-form
  `http://` requests, 403 for hosts not allowed, hop-by-hop and `Proxy-*` headers dropped, logs method/host/port
  only), `Dockerfile` (`python:3.12-alpine`, uid 10001), `build.sh` (tag `codefactory-egress-proxy:local`).

**Deployment constraint:** an internal network cannot publish ports, so in allowlist mode the worker must reach
sandboxes over `codefactory-sandboxes`: run the worker in a container attached to that network. `cf run` on a laptop
in allowlist mode would time out in `wait_ready`. That is why `open` stays the default.

### Tests

- `packages/modelproxy/tests/test_proxy.py` (29): grants, forwarding, header hygiene, 401/403/402/413/400/502,
  budget, no-ceiling, streaming pass-through byte for byte, usage injection, estimate, revoke mid-stream, `/v1/models`,
  no secrets in logs, in-process server start/stop.
- `packages/agent/tests/test_llm_endpoint.py` (4), `packages/runner/tests/test_model_access.py` (14: grant/revoke on
  every path, budget override, network policy, composition).
- `packages/sandbox/tests/test_network.py` (30, fake Docker client, extended with networks in `fake_docker.py`),
  `test_egress_proxy.py` (19: `proxy.py` run in-process; the same host cases as `host_allowed`).
- Docker: `packages/sandbox/tests/test_network_docker.py`: a sandbox in allowlist mode cannot reach an allowed host or
  `1.1.1.1` directly, reaches the allowed host through the proxy (plain HTTP and CONNECT), and gets 403 / a refused
  tunnel for the other host. `packages/runner/tests/test_model_proxy_docker.py`: the real agent-server runs a task
  with the scripted model reachable only through the proxy; every model call carries the proxy's `owner-` tag, spend
  = calls × usage × prices, grant revoked and server stopped afterwards, neither key nor token in the artifacts.

## Decisions and deviations

1. **`AgentEngine.open` got an optional `model_endpoint` keyword** (and `types.py` a `ModelEndpoint` protocol). Needed
   to pass the grant to the engine; additive, but it touches `types.py`/`testing.py`, which WS-G also edits
   (different hunks: WS-G adds `download`).
2. **The runner sets `SandboxSpec.network`** from settings (one line in `_execute` plus `runner/safety.py`), otherwise
   `CF_SANDBOX_NETWORK` would do nothing.
3. **Grant takes the whole `ModelRef`** (not just the model name): the proxy needs the prices and the upstream's
   `CF_*` variable names. Upstream is resolved per grant, so the `mock` profile also works through the proxy.
4. **One egress proxy per distinct allow-list**, shared and long-lived, rather than one per sandbox.
5. **402 for budget exhaustion**, 403 for a wrong model. The agent-server's own `max_budget_usd` (same prices) normally
   stops first with `budget_exceeded`; the proxy is the hard backstop, so a run it stops ends as an agent error.
6. **Unknown prices cost 0** in the proxy (warned at grant), as in the agent-server; the budget then cannot trigger.
7. **Allowed hosts are allowed on any port**; IP literals are accepted in allow-lists (the docker test uses them).

## Requests

- **Lead (docs):** update ARCHITECTURE §7 (step 5 now: model proxy + allow-list, the deployment constraint above),
  README (`sandbox-image/egress-proxy/build.sh`, `CF_MODEL_PROXY`, `CF_SANDBOX_NETWORK`), and CI's docker job to run
  `sandbox-image/egress-proxy/build.sh` (the docker test builds the image itself, from `python:3.12-alpine`, which
  must be pullable).
- **Lead (worker):** start one `ModelProxy` per worker process with `async with ModelProxy.from_settings(settings)`
  and pass it as `model_access` to `build_task_runner`; bind on an address sandboxes reach (`model_proxy_bind`), and
  in allowlist mode run the worker container on `codefactory-sandboxes`. Grants live in that process: a worker
  restart revokes all tokens (running tasks then fail their next model call, which is the safe direction).
- **WS-G (merge):** conflicts, if any, are in `runner.py` (constructor arg, the grant before `engine.open`, the revoke
  at the top of `_cleanup`), `agent/types.py` and `agent/testing.py` (open signature). All additive.
- **WS-K:** Kubernetes allowlist NetworkPolicies should allow egress to the egress proxy and the model proxy only;
  the egress image can be reused as is (`ALLOW_HOSTS`, `PORT`).

## Unverified

- Vizhi itself behind the proxy: `stream_options.include_usage`, `/v1/models` shape, real usage numbers. Only the
  scripted model and MockTransport were used.
- Allowlist mode with a worker running in a container on `codefactory-sandboxes` (the full task path); the docker test
  covers the network rules with `docker exec`, not an agent run. The model proxy through the egress proxy
  (`host.docker.internal` from the proxy container) is untested end to end.
- Linux hosts (CI): `host-gateway` for the model proxy and the egress proxy; whether a Linux host (not a container)
  could reach sandboxes on the internal network.
- Concurrency: concurrent calls of one task can overshoot the budget by the calls in flight; `ModelProxy` must be used
  from one event loop.

## Known limits (documented in `network.py`)

Sandboxes on `codefactory-sandboxes` can reach each other's agent-server port (each protected by its own session
key), and every egress proxy on the network is reachable from every sandbox, so allow-lists in use are effectively
shared. Fine while all allow-lists come from settings.
