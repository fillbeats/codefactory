# Status of Code Factory, 2027-01-02

What works, what is live, and what is known to be open. Reasons and details are in
[`DECISIONS.md`](DECISIONS.md) (the D-numbers below).

## In short

- **Works on one computer from start to end:** a request in Superfill, the agent in a sandbox, checks, a card to approve, a branch
  or pull request, the running app to open.
- **New: machines.** A user runs their tasks on their own computer or server: `install.sh`, `codefactory login`, `codefactory up`,
  in Docker or directly on the host. Guide: [`MACHINES.md`](MACHINES.md); to show it to others, open
  [`machines-overview.html`](machines-overview.html) in a browser.
- **Live since 2027-01-01**, beside Superfill, with users' computers only: `https://codefactory.fillbeats.com`. The server runs
  no task itself. A new version reaches it when it is deployed again by hand.
- **Waiting to be merged** (not on `main`, not deployed): Claude Code as the whole agent with an API key or a Claude login
  (D-104), `codefactory service` to run again after a reboot (D-105), and the Claude bridge installed from a lock file (D-106).

## Completed

| Area | What is there |
|---|---|
| **Tasks** | Build, change, explain, run an app; follow-ups on the same branch or pull request; begin an empty repository; resume what was not finished; an interrupted task goes on from what was done; budget and time limits; approval before every push (D-18, D-21, D-22, D-41, D-75, D-81) |
| **Models and agents** | Vizhi; Claude, OpenCode, Codex and Antigravity over ACP; Codex as the whole agent with the server's login (D-19, D-23, D-40, D-42). Each user chooses on the plugin page (D-38). A model may think for minutes (D-79) |
| **Seeing the result** | Screenshots on the task card (D-24); the app itself, running, at a link of its own (D-36, D-47) |
| **Machines** | Install with one command, login by approving in the browser (no token to copy), Docker or host mode, one task with `codefactory run --id`, list, logs, approve, cancel, revoke; apps open on the user's own computer; `--pass-env` for registry tokens (D-44, D-59, D-61 to D-66). A lost connection ends nothing for good (D-81) |
| **WebSocket and network security** | Each connection signs a one-time challenge with the machine's key and the server's address; browsers are refused; limits on connections, size, frames, memory and idle time; what a removed machine still does is cut off; no user can use up what others need (D-44, D-54, D-56, D-60, D-69) |
| **Sandbox security** | No credentials inside, no way to the private network, limits on disk, memory, processes and time, an egress allow-list that checks the name too, IPv6 included; a task's budget holds for every kind of call (D-16, D-45, D-46, D-58, D-80) |
| **Keys and secrets** | Keys a user writes in a request do not reach commit messages, pull requests or logs; the whole change is searched and a key in it is named before approval (D-55, D-62, D-64, D-67) |
| **What the agent builds** | It attacks its own servers with `cf-attack` before it finishes; the same tool runs against our own services (D-48). It attacks nothing else (D-70) |
| **A user's own computer** | A task never fills the disk (D-65) and ends nothing but what it started (D-66, D-71, D-74) |
| **Finished work is kept** | when the database goes away (D-68), when a file beside it cannot be written (D-73), byte for byte in any language (D-77). A push GitHub refuses says why (D-76), and a wrong answer of another server is one of our errors, tried again where that helps (D-72) |
| **Cost of a task** | The profile `smart` lets Vizhi pick a cheap or a strong model for each task and sends a shorter prompt; users can save their own Vizhi token and pay for their own tasks ([`SMART_ROUTING.md`](SMART_ROUTING.md), D-100, D-101). Both are off until chosen or set up |
| **Deployment** | Compose for one server, Kubernetes manifests with autoscaling (D-49, D-50). A small server beside Superfill in Coolify when only users' computers run tasks (D-85) |
| **Public repository** | PolyForm Noncommercial licence, contributor terms, `install.sh` that installs the command from a GitHub release, a workflow that makes the release (D-84). The first tag, v0.2.0, made the sandbox image and no release: GitHub had no Mac to try it on (D-85) |

## How it was checked

| Check | Last result |
|---|---|
| Unit tests, types, lint, import rules | 2,999 pass on macOS, 1 skipped; 0 type errors (2027-01-02, with the branches above). Last on Linux: 2,946 (2026-12-30) |
| Tests with a real Docker | 104 pass (2026-12-30) |
| `evals/machines` with real agents, a browser, attacks and outages | 43 of 43 in one run (2026-12-30). New since the last status: a machine that loses its network in the middle of a task |
| Fuzzing, 13 targets, `cf-attack` against our four services among them (1,474 attacks) | no finding (2026-12-30) |
| `evals/deployments`: Compose 19, Kubernetes 15 scenarios | all pass (2026-12-30, after the fixes of D-83) |
| `evals/deployments/laptops.py`: users' computers only, 8 scenarios | all pass (2026-12-30) |
| Since smart routing was merged in (`a4778cb`): real tasks on a machine and on the worker, with cancel and resume | 7 of 7 (2026-12-30). The unit tests above are of this version; the other rows are of `6229e57`, before the merge |
| Projects built by the agent and judged by tests of our own (testfactory N1 to N6) | all pass; N2 at the second try, N5 at the third, N6 after the fix of D-79 and a correction of its own tests (2026-12-29 and 30) |

## After merging

1. Release a new sandbox image. It now holds Claude Code, so accept Anthropic's Commercial Terms first (D-104).
2. Deploy again, and add `claude-native` to `CF_USER_PROFILES`.
3. On each computer: `codefactory update`, then `docker pull` of the new sandbox image.

## Needed for a server that runs tasks itself

The live deployment ("Option 3" in [`deploy/README.md`](../deploy/README.md)) does not need these.

1. **Superfill.** The plugin page, the machine login and the task cards are on Superfill's `main` (from `4b68c1f` on, which also
   repairs the update of a database that already has access control). Its migrations do not run by themselves: run
   `npm run db:migrate` (up to `0009`) before the new version starts, for example with the start command
   `npm run db:migrate && npm start`. Set `CODE_FACTORY_URL` and `CODE_FACTORY_SECRET`. With a CDN in front, set
   `TRUSTED_PROXIES=2`.
2. **Database.** Run Code Factory's migrations (up to `0004_machines`).
3. **An address for machines**, with TLS and WebSockets: `CF_MACHINE_PUBLIC_URL`, for example `https://machines.<domain>`. It must be
   exactly the address machines use, because they sign it. Behind a proxy also `CF_MACHINE_TRUST_FORWARDED=true`. What is in
   front must allow an answer to take 14 minutes in all: Google Cloud's load balancer ends each after 30 s until that is raised.
4. **A domain of its own for live apps**, with a wildcard certificate: `CF_LIVE_URL_TEMPLATE`. Never below Superfill's domain, or an
   app the agent built could reach its cookies.
5. **Images in a registry users can pull from:** API, worker, sandbox and `codefactory-machine`; then `CF_MACHINE_IMAGE` and
   `CF_MACHINE_SANDBOX_IMAGE`.
6. **Secrets:** `CF_SUPERFILL_SECRET`, `CF_INTERNAL_SERVICE_TOKEN`, `CF_VAULT_KEY`, the model keys, and new: `LIVE_POSTGRES_PASSWORD`
   (Compose) or `CF_LIVE_DATABASE_URL` (Kubernetes).
7. **GitHub App:** home page and callback on the production address instead of `localhost`.
8. **Only for users' own Vizhi tokens:** the pair from `cf secrets keygen --user-tokens`, the public key for the API and both for the worker and
   the machine gateway. Superfill needs the commit from `code-factory-vizhi-token` (on `main` since 2027-01-01), which hides what is typed.
   With users' computers only, `VIZHI_API_KEY` may then stay empty.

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
- When the connection ends, a task's agent is stopped. Its work is kept, its conversation is not. A crash or a power cut keeps
  only what an earlier interruption had saved.
- Some passwords in a request stay readable: four digits, a sentence that is a passphrase, `password word-word-word`.
- Git LFS files are neither fetched nor uploaded; the agent is told (D-78).
- Dependencies without a fixed version yet: `orjson`, `pillow`; packages of the base images (Trivy: API 53, worker 81, high).
  In Superfill, the high findings under `linkedom` are fixed on its branch `linkedom-parser-fixes`, not merged. Four
  moderate ones remain, under `drizzle-kit`, a development tool.

**Open since going live**
- Claude Code as the whole agent has run against a stand-in for Anthropic's API, not against the real one, and not on Linux.
- A Claude subscription login used through this product is outside Anthropic's terms for products; the account can be
  limited (D-102, D-104). An API key is the allowed way.
- Antigravity as a bridge answers and reads, but its file and command requests are refused, and Antigravity's terms forbid
  that use. Antigravity as the whole agent is not built: sign-in inside the sandbox is not solved.
- Claude with a user's own login or key does not run in the container install (clusters): how it gets the credential is
  not decided.
- One runner test, how much memory a 150 MB output costs, failed once in the whole Docker run on a Mac (157 MB, limit 100)
  and passes alone and in its file.

**Not tested**
- A managed Kubernetes cluster with several nodes, gVisor or Kata, KEDA, real TLS proxies in front.
- Windows (the command runs on macOS and Linux).
- Many users at once on a real server; 150 machines reconnecting together were.
