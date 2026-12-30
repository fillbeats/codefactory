# Status of Code Factory, 2026-12-30

What works, what is needed before it goes live, and what is known to be open. Reasons and details are in
[`DECISIONS.md`](DECISIONS.md) (the D-numbers below).

## In short

- **Works on one computer from start to end:** a request in Superfill, the agent in a sandbox, checks, a card to approve, a branch
  or pull request, the running app to open.
- **New: machines.** A user runs their tasks on their own computer or server: `install.sh`, `codefactory login`, `codefactory up`,
  in Docker or directly on the host. Guide: [`MACHINES.md`](MACHINES.md).
- **Not live yet.** It needs addresses with TLS, images in a registry and the matching Superfill version: see "Needed".

## Completed

| Area | What is there |
|---|---|
| **Tasks** | Build, change, explain, run an app; follow-ups on the same branch or pull request; begin an empty repository; resume what was not finished; an interrupted task goes on from what was done; budget and time limits; approval before every push (D-18, D-21, D-22, D-41, D-75, D-81) |
| **Models and agents** | Vizhi; Claude, OpenCode, Codex and Antigravity over ACP; Codex as the whole agent with the server's login (D-19, D-23, D-40, D-42). Each user chooses on the plugin page (D-38). A model may think for minutes (D-79) |
| **Seeing the result** | Screenshots on the task card (D-24); the app itself, running, at a link of its own (D-36, D-47) |
| **Machines** | Install with one command, login by approving in the browser (no token to copy), Docker or host mode, one task with `codefactory run --id`, list, logs, approve, cancel, revoke; apps open on the user's own computer; `--pass-env` for registry tokens (D-44, D-59, D-61 to D-66). A lost connection ends nothing for good (D-81) |
| **WebSocket and network security** | Each connection signs a one-time challenge with the machine's key and the server's address; browsers are refused; limits on connections, size, frames, memory and idle time; what a removed machine still does is cut off; no user can use up what others need (D-44, D-54, D-56, D-60, D-69) |
| **Sandbox security** | No credentials inside, no way to the private network, limits on disk, memory, processes and time, an egress allow-list that checks the name too, IPv6 included; a task's budget holds for every kind of call (D-16, D-45, D-46, D-58, D-80) |
| **Keys and secrets** | Keys a user writes in a request do not reach commit messages, pull requests or logs; the whole change is searched and a key in it is named before approval (D-55, D-62, D-64, D-67); what other servers answer reaches no log or page with a key in it (D-72) |
| **What the agent builds** | It attacks its own servers with `cf-attack` before it finishes; the same tool runs against our own services (D-48). It attacks nothing else (D-70) |
| **A user's own computer** | A task never fills the disk (D-65) and ends nothing but what it started (D-66, D-71, D-74) |
| **Finished work is kept** | when the database goes away (D-68), when a file beside it cannot be written (D-73), byte for byte in any language (D-77). A push GitHub refuses says why (D-76) |
| **Deployment** | Compose for one server, Kubernetes manifests with autoscaling (D-49, D-50) |

## How it was checked

| Check | Last result |
|---|---|
| Unit tests, types, lint, import rules | 2,211 pass, 0 type errors (2026-12-30, this version) |
| `cf-attack` against our four services | 1,474 attacks, no problem (2026-12-30) |
| Fuzzing, 12 targets | no finding (2026-12-29) |
| `evals/deployments`: Compose 17, Kubernetes 14 scenarios | all pass (2026-12-29) |
| `evals/machines` with real agents, a browser and outages | 34 of 35, and the one that failed (S1) passed when run again after its fix (2026-12-29), before D-64 to D-66 |
| Projects built by the agent and judged by tests of our own (testfactory N1 to N5) | all pass, N5 only at the third try (2026-12-29) |

**Still to run on this exact version** (the parts changed by D-64 to D-66 have their own tests, and the application case of D-66 was
tried by hand): the machines harness with real agents, scenario W3 with its larger disk, both deployment harnesses, all fuzz
targets together, and the CI job on Linux (its last run had two failing tests, both corrected since).

## Needed before it goes live

1. **Superfill.** The plugin page, the machine login and the task cards are on Superfill's branch `plugin-pages-live-apps-viewer`.
   Merge it, run its database migrations (up to `0009`), set `CODE_FACTORY_URL` and `CODE_FACTORY_SECRET`. With a CDN in front, set
   `TRUSTED_PROXIES=2`.
2. **Database.** Run Code Factory's migrations (up to `0004_machines`).
3. **An address for machines**, with TLS and WebSockets: `CF_MACHINE_PUBLIC_URL`, for example `https://machines.<domain>`. It must be
   exactly the address machines use, because they sign it. Behind a proxy also `CF_MACHINE_TRUST_FORWARDED=true`.
4. **A domain of its own for live apps**, with a wildcard certificate: `CF_LIVE_URL_TEMPLATE`. Never below Superfill's domain, or an
   app the agent built could reach its cookies.
5. **Images in a registry users can pull from:** API, worker, sandbox and `codefactory-machine`; then `CF_MACHINE_IMAGE` and
   `CF_MACHINE_SANDBOX_IMAGE`.
6. **Secrets:** `CF_SUPERFILL_SECRET`, `CF_INTERNAL_SERVICE_TOKEN`, `CF_VAULT_KEY`, the model keys, and new: `LIVE_POSTGRES_PASSWORD`
   (Compose) or `CF_LIVE_DATABASE_URL` (Kubernetes).
7. **GitHub App:** home page and callback on the production address instead of `localhost`.

Steps: [`deploy/README.md`](../deploy/README.md).

## Known and open

**Limits by design**
- **Host mode:** the agent has the user's own rights. It is kept from what it would meet by accident, not from what it would do on
  purpose. For code you do not trust, use Docker mode.
- An app kept running on a user's computer can be opened by other pages in their browser, and with Docker before 28 on Linux by
  the local network.
- A machine's token for cloning can read one repository for up to an hour. It is not taken back when the machine is removed, because
  Superfill gives the same one to all tasks on that repository.
- A page of one live app can set a cookie that the browser also sends to the other live apps (it can never read theirs). Browsers stop
  that for domains on the [Public Suffix List](https://publicsuffix.org/): put the domain for live apps on it.
- The egress allow-list cannot see a name that is encrypted (ECH).
- Dependencies without a fixed version yet: `orjson`, `pillow`; packages of the base images (Trivy: API 53, worker 81, high).

**Not tested**
- A managed Kubernetes cluster with several nodes, gVisor or Kata, KEDA, real TLS proxies in front.
- Windows (the command runs on macOS and Linux).
- Many users at once on a real server; 150 machines reconnecting together were.
